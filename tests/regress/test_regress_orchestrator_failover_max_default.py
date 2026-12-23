"""回归守卫: XIAOLEI_AGENT_FAILOVER_MAX 默认 1→3 (2026-11-02)

背景:
  多臂老虎机 JS 编排 (run 1793519747) 4 个 Coder agent 并发 429 饿死:
  每个 agent 只重派 1 次（旧默认 XIAOLEI_AGENT_FAILOVER_MAX=1），
  429 退避窗口 4.4s/12s/42s/… 第 2 次重派大概率仍落在窗口内 → 整条 DAG 全灭。

  Claude Code workflow 机制（对齐目标）: 每个 agent() 最多 5 次独立重启。
  这里先提默认到 3（×2 墙递增, 封顶 600s），后续可再提。

守卫点:
  1. 源码里默认值确实是 "3"（非 "1"）
  2. 未设 env 时，_execute_agent 实际调用 _failover 循环 3 次（首跑 + 3 次重派）
  3. env 设 0 仍可关闭（回滚路径）
  4. env 显式设 1 尊重低值（测试/运维兜底）
"""
import asyncio
import os
import re
from pathlib import Path

import pytest


def test_source_default_is_3():
    """源码级守卫: 默认值必须是 3，防止未来重构回退到 1。"""
    orch_path = (
        Path(__file__).resolve().parents[2]
        / "core" / "multi_agent_v2" / "orchestration" / "orchestrator.py"
    )
    src = orch_path.read_text(encoding="utf-8")
    m = re.search(r'XIAOLEI_AGENT_FAILOVER_MAX",\s*"(\d+)"\)', src)
    assert m, f"未在 orchestrator.py 找到 XIAOLEI_AGENT_FAILOVER_MAX 默认值, 源码:\n{src[:2000]}"
    assert m.group(1) == "3", f"默认值应为 3, 实际 {m.group(1)}"


class _FakeFailAgent:
    """execute 永远返回 llm_error（模拟 429 耗尽），记录调用次数。"""

    def __init__(self):
        self.agent_id = "fake"
        self.agent_name = "fake"
        self._agent_label = "fake"
        self.call_count = 0

    def execute(self, task):
        from core.multi_agent_v2.agents.base.models import ActionResult
        self.call_count += 1
        r = ActionResult(
            success=False,
            error="LLM 退避重试耗尽",
            exit_reason="llm_error",
        )
        return asyncio.ensure_future(self._ret(r))

    async def _ret(self, r):
        await asyncio.sleep(0)
        return r

    def reset(self):
        pass


def _patch_pool(monkeypatch, agent):
    import core.multi_agent_v2.orchestration.orchestrator as orch

    async def _acquire(label=""):
        return agent

    def _release(a):
        pass

    monkeypatch.setattr(orch._agent_pool, "acquire", _acquire)
    monkeypatch.setattr(orch._agent_pool, "release", _release)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("XIAOLEI_AGENT_FAILOVER_MAX", raising=False)
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    # 2026-11-02: 这些测试的 _FakeFailAgent 没挂 last_activity_ref，stall 看门狗
    # 默认开启会让「总耗时 <1s」这类断言因轮询 1s sleep 而略超。关掉 stall 走回滚路径。
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "0")
    yield


def test_default_failover_runs_3_times(monkeypatch):
    """env 未设 → 默认 3 次重派（首跑 + 3 重派 = 4 次调用）。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _FakeFailAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("t", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.call_count == 4, (
        f"默认 3 次重派 → 共 4 次, 实际 {fake.call_count}"
    )


def test_env_zero_disables_failover(monkeypatch):
    """env=0 → 关闭 failover，仅 1 次调用（首跑）。"""
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "0")
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _FakeFailAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("t", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.call_count == 1, f"failover=0 应只调用 1 次, 实际 {fake.call_count}"


def test_env_one_respects_low_value(monkeypatch):
    """env=1 → 尊重低值，共 2 次调用（首跑 + 1 重派）。"""
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "1")
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _FakeFailAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("t", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.call_count == 2, f"failover=1 应共 2 次, 实际 {fake.call_count}"


# ────────────────────────────────────────────────────────────────────────
# 429 暂停守卫 (2026-11-02): failover 前等 429 冷却窗口走完
#   对齐 Claude Code run-pause 语义（run pauses rather than failing that agent）
# ────────────────────────────────────────────────────────────────────────

import time as _time


def test_429_pause_returns_remaining_when_cooling(monkeypatch):
    """429 冷却窗口未走完 → _429_pause_seconds 返回剩余秒数（≤ cap）。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    # 打桩 global_429_cooldown_until 返回 30s 后的时间点
    _target = _time.time() + 30
    monkeypatch.setattr(
        orch.__dict__.get("_429_cooldown_until_stub", None) or orch,
        "_429_cooldown_until_stub", None,  # 确保没已存属性
        raising=False,
    )
    # 直接打桩 llm_backend 的函数
    import core.engine.llm_backend as _llm_backend
    monkeypatch.setattr(_llm_backend, "global_429_cooldown_until",
                        lambda provider=None: _target)
    # cap 默认 90s → remaining=30s < cap → 返回 30
    monkeypatch.setenv("XIAOLEI_AGENT_429_PAUSE_CAP", "90")
    got = orch._429_pause_seconds()
    assert 28.0 <= got <= 30.5, f"应返回 ~30s, 实际 {got}"


def test_429_pause_capped_at_env_value(monkeypatch):
    """429 冷却剩余 > cap → 只返回 cap（fail-open，不对齐 provider_health 卡死原则）。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch
    import core.engine.llm_backend as _llm_backend

    _target = _time.time() + 300   # 300s 剩余
    monkeypatch.setattr(_llm_backend, "global_429_cooldown_until",
                        lambda provider=None: _target)
    monkeypatch.setenv("XIAOLEI_AGENT_429_PAUSE_CAP", "90")
    got = orch._429_pause_seconds()
    assert got <= 90.5, f"cap=90s 时应 ≤90s, 实际 {got}"


def test_429_pause_zero_when_cooling_done(monkeypatch):
    """429 冷却已走完 → 返回 0.0，不阻塞。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch
    import core.engine.llm_backend as _llm_backend

    monkeypatch.setattr(_llm_backend, "global_429_cooldown_until",
                        lambda provider=None: 0.0)   # 无冷却
    monkeypatch.setenv("XIAOLEI_AGENT_429_PAUSE_CAP", "90")
    got = orch._429_pause_seconds()
    assert got == 0.0, f"无冷却时应返回 0.0, 实际 {got}"


def test_429_pause_disabled_via_env(monkeypatch):
    """XIAOLEI_AGENT_429_PAUSE_CAP=0 → 关闭暂停（回滚路径），无论冷却是否走完都返回 0。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch
    import core.engine.llm_backend as _llm_backend

    _target = _time.time() + 300
    monkeypatch.setattr(_llm_backend, "global_429_cooldown_until",
                        lambda provider=None: _target)
    monkeypatch.setenv("XIAOLEI_AGENT_429_PAUSE_CAP", "0")
    got = orch._429_pause_seconds()
    assert got == 0.0, f"cap=0 应关闭暂停, 实际 {got}"


def test_failover_sleeps_during_429_cooling(monkeypatch):
    """LLM 类失败 + 429 冷却 30s → failover 前真实 asyncio.sleep 30s（有上界保护）。

    2026-11-02: 4 个 JS 编排 agent 并发 429 饿死场景。每次重派前先等冷却窗口
    走完，命中率显著提高（对齐 Claude Code run-pause 语义）。
    测试里把 cap 设小（0.5s）避免真等 30s。
    """
    import core.multi_agent_v2.orchestration.orchestrator as orch
    import core.engine.llm_backend as _llm_backend

    # 冷却 30s 剩余，但 cap=0.5s → sleep 上限 0.5s
    monkeypatch.setattr(_llm_backend, "global_429_cooldown_until",
                        lambda provider=None: _time.time() + 30.0)
    monkeypatch.setenv("XIAOLEI_AGENT_429_PAUSE_CAP", "0.5")
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "1")  # 只跑 1 次重派

    fake = _FakeFailAgent()
    _patch_pool(monkeypatch, fake)

    _t0 = _time.time()
    async def main():
        return await orch._execute_agent("t", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    _elapsed = _time.time() - _t0
    assert not ar.success
    assert fake.call_count == 2, f"首跑 + 1 重派 = 2, 实际 {fake.call_count}"
    # 至少等了 0.4s（cap=0.5s 减去误差）
    assert _elapsed >= 0.3, f"应等 ≥0.3s（429 暂停生效），实际 {_elapsed:.2f}s"


def test_failover_no_sleep_when_429_cooling_done(monkeypatch):
    """429 冷却已走完 → failover 不 sleep（立即重派），总耗时 < 1s。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch
    import core.engine.llm_backend as _llm_backend

    monkeypatch.setattr(_llm_backend, "global_429_cooldown_until",
                        lambda provider=None: 0.0)   # 无冷却
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "1")

    fake = _FakeFailAgent()
    _patch_pool(monkeypatch, fake)

    _t0 = _time.time()
    async def main():
        return await orch._execute_agent("t", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    _elapsed = _time.time() - _t0
    assert not ar.success
    assert fake.call_count == 2
    assert _elapsed < 1.0, f"无冷却时不应 sleep，总耗时应 <1s，实际 {_elapsed:.2f}s"


# ────────────────────────────────────────────────────────────────────────
# stallMs 看门狗守卫 (2026-11-02, commit b: 输出空闲才判挂死)
#   对齐 Claude Code workflow stallMs 语义：agent 持续产出就续命，
#   只有连续 N 秒无产出才判挂死。治 chess_rules 大任务 38min 被固定墙砍死。
# ────────────────────────────────────────────────────────────────────────


def _make_stall_fake(produce_interval: float, total_duration: float):
    """构造一个 fake agent：每 produce_interval 秒刷一次 last_activity_ref，
    跑 total_duration 秒后返回成功结果。模拟「持续写文件」的大任务。"""
    from core.multi_agent_v2.agents.base.models import ActionResult

    class _StallAgent:
        def __init__(self):
            self.agent_id = "fake"
            self.agent_name = "fake"
            self._agent_label = "fake"
            self.calls = 0
            # 模拟 WorkAgent.execute 起跑时初始化 ref（orchestrator 读它判 idle）
            import time as _t
            self.last_activity_ref = [_t.monotonic()]

        def execute(self, task):
            self.calls += 1
            import time as _t
            _start = _t.monotonic()
            _i = 0
            return asyncio.ensure_future(self._run(_start, total_duration, produce_interval, _i))

        async def _run(self, _start, _total, _interval, _i):
            import time as _t
            # 持续「产出」：每 _interval 秒刷一次活动戳，共 _total 秒
            while (_t.monotonic() - _start) < _total:
                await asyncio.sleep(_interval)
                self.last_activity_ref[0] = _t.monotonic()
            return ActionResult(
                success=True, output="done", exit_reason="plan_completed",
            )

        def reset(self):
            pass

    return _StallAgent()


def test_stall_watchdog_keeps_alive_during_active_output(monkeypatch):
    """agent 持续产出（每 0.5s 刷活动戳）跑 4s > 固定墙 2s → stall 看门狗续命，不判超时。

    2026-11-02 chess_rules 现场反向验证：固定墙 600s/1200s 会把持续写文件 38min
    的大任务砍死；stall 看门狗下只要还在产出就续命（直到绝对上限）。
    """
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "1")      # 1s 无产出才判挂死
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS_CAP", "60") # 绝对上限 60s（测试短）
    monkeypatch.delenv("XIAOLEI_AGENT_FAILOVER_MAX", raising=False)
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _make_stall_fake(produce_interval=0.5, total_duration=4.0)
    _patch_pool(monkeypatch, fake)

    async def main():
        # 固定墙 timeout=2s（比 4s 任务短）—— 旧行为会在 2s 砍死；
        # stall 看门狗下 agent 持续产出 → 4s 跑完成功。
        return await orch._execute_agent("t", "lbl", 2, {"timeout": 2})

    ar = asyncio.run(main())
    assert ar.success, f"stall 看门狗应续命到 agent 跑完，实际 error={ar.error} exit={ar.exit_reason!r}"


def test_stall_watchdog_kills_truly_idle_agent(monkeypatch):
    """agent 产出后彻底停住（不再刷活动戳）> stall 窗口 → 判挂死（agent_timeout）。

    对齐 Claude Code "agent stalled"：输出停止到达够久就重启/判死，不无限等。
    """
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "1")     # 1s 无产出判挂死
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS_CAP", "60")
    monkeypatch.delenv("XIAOLEI_AGENT_FAILOVER_MAX", raising=False)
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    import core.multi_agent_v2.orchestration.orchestrator as orch
    import time as _t

    class _IdleAgent:
        def __init__(self):
            self.agent_id = "fake"
            self.agent_name = "fake"
            self._agent_label = "fake"
            self.calls = 0
            self.last_activity_ref = [_t.monotonic()]

        def execute(self, task):
            self.calls += 1
            import time as _t
            _start = _t.monotonic()
            return asyncio.ensure_future(self._run(_start))

        async def _run(self, _start):
            import time as _t
            # 前 0.5s 有产出，之后彻底停住（不再刷 ref），睡 6s（> stall 1s）
            await asyncio.sleep(0.5)
            self.last_activity_ref[0] = _t.monotonic()  # 最后一次产出
            await asyncio.sleep(6.0)  # 之后一直 idle → 看门狗应判挂死
            from core.multi_agent_v2.agents.base.models import ActionResult
            return ActionResult(success=True, output="should_not_reach", exit_reason="plan_completed")

        def reset(self):
            pass

    fake = _IdleAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("t", "lbl", 2, {"timeout": 2})

    ar = asyncio.run(main())
    assert not ar.success, f"idle agent 应被判挂死，实际 success={ar.success}"
    assert ar.exit_reason == "agent_timeout", f"实际 exit_reason={ar.exit_reason!r}"


def test_stall_watchdog_absolute_cap(monkeypatch):
    """绝对上限（XIAOLEI_AGENT_STALL_MS_CAP）到点 → 即使还在产出也砍（防真挂死烧额度）。

    stall 看门狗开启（STALL_MS=2 足够宽，agent 每 0.5s 产出一次不触 stall），
    但绝对上限 cap=1s 到点先砍。关闭 failover（=0）隔离单次砍墙行为。
    验证：cap < stall 空闲时，cap 优先生效（防真挂死烧额度是硬约束）。
    """
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "2")     # stall 窗口 2s（宽，不触）
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS_CAP", "1") # 绝对上限 1s（先到点）
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "0") # 关 failover，隔离单次砍墙
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    import core.multi_agent_v2.orchestration.orchestrator as orch
    import time as _t

    class _LongAgent:
        def __init__(self):
            self.agent_id = "fake"
            self.agent_name = "fake"
            self._agent_label = "fake"
            self.calls = 0
            self.last_activity_ref = [_t.monotonic()]

        def execute(self, task):
            self.calls += 1
            import time as _t
            return asyncio.ensure_future(self._run())

        async def _run(self):
            import time as _t
            # 跑 5s（远超绝对上限 1s）
            while (_t.monotonic() - _t.monotonic()) < 0:
                await asyncio.sleep(0.1)
            await asyncio.sleep(5.0)
            from core.multi_agent_v2.agents.base.models import ActionResult
            return ActionResult(success=True, output="should_not_reach", exit_reason="plan_completed")

        def reset(self):
            pass

    fake = _LongAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("t", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success, f"绝对上限应砍掉长跑 agent，实际 success={ar.success}"
    assert ar.exit_reason == "agent_timeout", f"实际 exit_reason={ar.exit_reason!r}"


def test_stall_disabled_falls_back_to_fixed_wall(monkeypatch):
    """XIAOLEI_AGENT_STALL_MS=0 → 回滚路径：走旧的固定墙 wait_for(timeout)，
    agent 跑 timeout 秒后被砍（即使持续产出）。验证回滚开关有效。"""
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "0")    # 关 stall 看门狗
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS_CAP", "0") # 关绝对上限
    monkeypatch.delenv("XIAOLEI_AGENT_FAILOVER_MAX", raising=False)
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    import core.multi_agent_v2.orchestration.orchestrator as orch
    import time as _t

    fake = _make_stall_fake(produce_interval=0.2, total_duration=5.0)
    _patch_pool(monkeypatch, fake)

    async def main():
        # 固定墙 1s < 任务 5s → 旧行为 1s 砍死
        return await orch._execute_agent("t", "lbl", 1, {"timeout": 1})

    ar = asyncio.run(main())
    assert not ar.success, f"stall 关闭时应走固定墙，1s 砍死 5s 任务，实际 success={ar.success}"
    assert ar.exit_reason == "agent_timeout", f"实际 exit_reason={ar.exit_reason!r}"


def test_workflow_effective_timeout_single_node_stall_cap(monkeypatch):
    """js_workflow._effective_timeout 单节点 + stallMs 开启 → 总预算升到 stall cap（3600s）。

    2026-11-02 现场（第三道墙）: chess_rules_big 单节点任务持续写 1000+ 行，
    外层 Timeout after 1200s 整体砍掉（旧公式 max(1200, 600*1)=1200, per-node
    显式 timeout: 3600 完全不参与总预算计算）→ failover 重派救不回（重派的是整个
    workflow 不是单节点）。stallMs 看门狗内层修了，外层总墙漏了。
    守卫：stall 开启时单节点总预算必须 = min(stall_cap, 3600s)，stall 关闭时逐字节
    保持旧行为（1200s / 4节点 2400s），显式 env 兜底不变。
    """
    monkeypatch.delenv("XIAOLEI_WORKFLOW_TIMEOUT", raising=False)
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "900")
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS_CAP", "3600")
    import core.multi_agent_v2.workflow.js_workflow as jsw
    from core.multi_agent_v2.orchestration.orchestrator import agent_stall_ms, agent_stall_cap

    assert agent_stall_ms() > 0, "前提: 看门狗开启"
    wf = jsw.ClaudeCodeWorkflow(jsw.WorkflowConfig())

    _single = "agent('x', {label: 'n', timeout: 3600})"
    _multi = "agent(a); agent(b); agent(c); agent(d)"

    _t1 = wf._effective_timeout(_single)
    assert _t1 == 3600, f"单节点 stall 开启应升到 3600s, 实际 {_t1} (旧行为 1200)"

    _t2 = wf._effective_timeout(_multi)
    assert _t2 == 3600, f"多节点 stall 开启应封顶 3600s, 实际 {_t2}"

    # 回滚路径: stall 关闭 → 逐字节保持旧公式
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "0")
    _t3 = wf._effective_timeout(_single)
    assert _t3 == 1200, f"stall 关闭单节点应保持旧行为 1200s, 实际 {_t3}"
    _t4 = wf._effective_timeout(_multi)
    assert _t4 == 2400, f"stall 关闭 4 节点应保持旧行为 600*4=2400s, 实际 {_t4}"

    # 显式 env 兜底: 无论 stall 与否都直接生效
    monkeypatch.setenv("XIAOLEI_WORKFLOW_TIMEOUT", "9999")
    assert wf._effective_timeout(_single) == 9999
