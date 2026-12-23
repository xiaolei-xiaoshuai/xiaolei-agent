"""回归守卫: P1 — agent llm_timeout / llm_unavailable_suspended 自动 failover 重派

背景 (2026-10-27 超级马里多 Agent 事故):
  DAG 的 mario_arch 节点撞 180s LLM 墙 exit_reason=llm_timeout → DAG 全 skip →
  整条编排"无结果"。单 agent 失败即全败是放大器, P0/P0.5 治了 LLM 层 180s 墙,
  P1 治 agent 层: LLM 类失败 (llm_timeout/llm_unavailable_suspended/llm_error)
  自动 failover 重派 1 次, 带 partial 上下文恢复 (对齐 2026-10-20 W1 挂起语义),
  不拖垮整条 DAG。

  实测 (1793092009 快照): mario_arch 节点 status=failed, 下游全 skip。
  P1 治后: 该节点 LLM 失败 → 自动重派 → 若重派成功, DAG 继续; 重派仍失败才 skip。

守卫点 (TDD 先红后绿):
  1. LLM 类失败 (error 含 llm_timeout) → 触发 1 次 failover 重派
  2. 工具类失败 (error 含 ToolExecutionError, 非 LLM 类) → 不触发 failover
  3. failover 后成功 → ar.success=True, 重派生效
  4. failover 后仍失败 (且 _failover_max=1 耗尽) → 返回失败 ar, DAG 可据此 skip
  5. env XIAOLEI_AGENT_FAILOVER_MAX=0 → 关闭 failover (回滚路径)
  6. 源码守卫: orchestrator.py 必须存在 failover 逻辑 (防未来重构删除)
"""
import asyncio
import os
import time
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _reset_failover_env(monkeypatch):
    """每个测试前清理 failover env, 防止跨用例污染。"""
    monkeypatch.delenv("XIAOLEI_AGENT_FAILOVER_MAX", raising=False)
    # P4: 超时钳制默认会把 0.05s 抬到 120s, 测试要制造"立刻撞墙"必须关掉
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    # 2026-11-02: 这些测试的 fake agent 没挂 last_activity_ref，stall 看门狗
    # 默认开启会让固定墙 wait_for 的旧断言（spy wait_for 序列 / 总耗时 <1s）对不上。
    # 关掉 stall 看门狗走回滚路径（固定墙旧行为），保持既有断言语义不变。
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "0")
    yield


class _FakeWorkAgent:
    """模拟 WorkAgent: execute 按预置脚本返回结果, 记录调用次数。"""

    def __init__(self, results):
        """results: list, 每次 execute 弹出一个 ActionResult (弹完重复最后一个)。"""
        self._results = list(results)
        self._i = 0
        self.agent_id = "fake"
        self.agent_name = "fake"
        self._agent_label = "fake"

    def execute(self, task):
        """同步返回 awaitable (匹配 WorkAgent.execute 的调用方式)。"""
        idx = self._i
        self._i += 1
        r = self._results[min(idx, len(self._results) - 1)]
        return asyncio.ensure_future(self._ret(r))

    async def _ret(self, r):
        # 极小延迟模拟真实 execute
        await asyncio.sleep(0)
        return r

    def reset(self):
        pass

    @property
    def call_count(self):
        return self._i


def _result(success, output="", error="", exit_reason=""):
    from core.multi_agent_v2.agents.base.models import ActionResult
    return ActionResult(
        success=success, output=output, error=error, exit_reason=exit_reason,
    )


def _patch_pool(monkeypatch, agent: _FakeWorkAgent):
    """打桩 _agent_pool.acquire/release 返回 fake agent (async acquire)。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    async def _acquire(label=""):
        return agent

    def _release(a):
        pass

    monkeypatch.setattr(orch._agent_pool, "acquire", _acquire)
    monkeypatch.setattr(orch._agent_pool, "release", _release)


def test_failover_triggers_on_llm_timeout(monkeypatch):
    """LLM 类失败 (error 含 llm_timeout) → 触发 1 次 failover 重派, 第 2 次成功。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _FakeWorkAgent([
        _result(False, error="LLM 调用超时", exit_reason="llm_timeout"),
        _result(True, output="ok", exit_reason="plan_completed"),
    ])
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("test task", "test_label", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert ar.success, f"failover 后应成功, 实际 error={ar.error}"
    assert fake.call_count == 2, f"应调用 2 次 (首次失败 + failover 重派), 实际 {fake.call_count}"


def test_no_failover_on_tool_failure(monkeypatch):
    """工具类失败 (非 LLM 类, error 不含 llm 关键字) → 不触发 failover。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _FakeWorkAgent([
        _result(False, error="ToolExecutionError: write_file 路径不存在", exit_reason="tool_error"),
    ])
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("test task", "test_label", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success, "工具失败应返回失败"
    assert fake.call_count == 1, f"工具失败不应 failover, 实际 {fake.call_count} 次"


def test_failover_exhausted_returns_failure(monkeypatch):
    """failover 默认 3 次仍 LLM 失败 (全挂) → _failover_max=3 耗尽, 返回失败。

    2026-11-02: 默认值 1→3（并发 429 饿死场景），本用例改为显式给 max=3 并验证
    首次 + 3 次重派 = 4 次调用。"""
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "3")
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _FakeWorkAgent([
        _result(False, error="LLM 调用超时", exit_reason="llm_timeout"),
        _result(False, error="LLM 调用超时", exit_reason="llm_timeout"),
    ])
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("test task", "test_label", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success, "failover 耗尽后应返回失败"
    assert "LLM" in (ar.error or ""), f"error 应保留 LLM 类信息, 实际 {ar.error}"
    assert fake.call_count == 4, f"failover 耗尽共 4 次（1+3）, 实际 {fake.call_count}"


def test_failover_disabled_via_env(monkeypatch):
    """env XIAOLEI_AGENT_FAILOVER_MAX=0 → 关闭 failover (回滚路径)。"""
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "0")
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _FakeWorkAgent([
        _result(False, error="LLM 调用超时", exit_reason="llm_timeout"),
    ])
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("test task", "test_label", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success, "failover 关闭后 LLM 失败应直接返回"
    assert fake.call_count == 1, f"failover 关闭不应重派, 实际 {fake.call_count} 次"


def test_failover_covers_suspended(monkeypatch):
    """llm_unavailable_suspended (W1 挂起) 也触发 failover (对齐 W1 语义)。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _FakeWorkAgent([
        _result(False, error="子代理首调 LLM 180s 无响应 → 已挂起", exit_reason="llm_unavailable_suspended"),
        _result(True, output="ok", exit_reason="plan_completed"),
    ])
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("test task", "test_label", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert ar.success, "llm_unavailable_suspended 应触发 failover"
    assert fake.call_count == 2


def test_orchestrator_patched_code_exists():
    """源码级守卫: orchestrator.py 必须存在 P1 failover 逻辑。"""
    orch_path = Path(__file__).resolve().parents[2] / "core" / "multi_agent_v2" / "orchestration" / "orchestrator.py"
    src = orch_path.read_text(encoding="utf-8")
    assert "XIAOLEI_AGENT_FAILOVER_MAX" in src, "缺少 failover env 读取"
    assert "failover" in src, "缺少 failover 逻辑"
    assert "llm_timeout" in src, "failover 未覆盖 llm_timeout"
    assert "llm_unavailable_suspended" in src, "failover 未覆盖 llm_unavailable_suspended"


# ────────────────────────────────────────────────────────────────────────
# 边界守卫 (2026-10-27 复核补): failover 路径自身的健壮性
#   修复 #019 同类问题: reset() 抛异常 → release 被跳过 → 池泄漏
#   重派撞墙 → 必须保留 exit_reason=llm_timeout, 不退化外层笼统"超时"
#   重派抛异常 → 不冒泡到外层, 保留 failover 预算语义
# ────────────────────────────────────────────────────────────────────────

class _RetryTimeoutAgent:
    """首次 LLM 超时, 重派时 execute 永不返回 (模拟重派本身撞墙)。"""

    def __init__(self):
        self.agent_id = "fake"
        self.agent_name = "fake"
        self._agent_label = "fake"
        self.call_count = 0
        self.released = 0

    def execute(self, task):
        self.call_count += 1
        if self.call_count == 1:
            return asyncio.ensure_future(self._ret(_result(
                False, error="LLM 调用超时", exit_reason="llm_timeout")))
        return asyncio.ensure_future(asyncio.sleep(3600))

    async def _ret(self, r):
        await asyncio.sleep(0)
        return r

    def reset(self):
        pass


def test_failover_retry_timeout_keeps_timeout_reason(monkeypatch):
    """重派本身超时 → exit_reason 是 agent_timeout (P4 语义统一, 不退化外层"超时")。

    2026-11-02: 默认 failover max=3，本用例显式设 max=1 保持「首次 + 1 次重派」
    的原断言语义（防池泄漏的语义不变，只是把 failover 次数钉到 1）。"""
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "1")
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _RetryTimeoutAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("test task", "test_label", 0.05, {"timeout": 0.05})

    ar = asyncio.run(main())
    assert not ar.success
    assert ar.exit_reason == "agent_timeout", (
        f"重派超时应保留 agent_timeout, 实际 exit_reason={ar.exit_reason!r}")
    # 首次 + 重派 = 2 次; 不因重派超时变成 3 次 (预算仍由 _failover_max 控)
    assert fake.call_count == 2, f"应调用 2 次, 实际 {fake.call_count}"


class _ResetRaisesAgent:
    """首次失败触发 failover; 重派 agent 的 reset() 抛异常 → release 仍必须调用。"""

    def __init__(self):
        self.agent_id = "fake"
        self.agent_name = "fake"
        self._agent_label = "fake"
        self.call_count = 0

    def execute(self, task):
        self.call_count += 1
        ok = self.call_count > 1
        return asyncio.ensure_future(self._ret(_result(
            ok, output="ok" if ok else "",
            error="" if ok else "LLM 调用超时",
            exit_reason="" if ok else "llm_timeout")))

    async def _ret(self, r):
        await asyncio.sleep(0)
        return r

    def reset(self):
        raise RuntimeError("reset 炸了")


def test_failover_reset_failure_still_releases(monkeypatch):
    """reset() 抛异常 → release 仍被调用 (防池泄漏, 修复 #019 同类)。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _ResetRaisesAgent()
    releases = []

    async def _acquire(label=""):
        return fake

    # 2026-11-20 迁移: 门控默认 auto→on 后, 节点**成功**结束走 standby 分支
    # (release(a, standby=True, label=...)) — 打桩签名必须收下 kwargs, 否则
    # 外层 finally 的 standby release 抛 TypeError 不记账 (本例第二次重派成功)。
    monkeypatch.setattr(orch._agent_pool, "acquire", _acquire)
    monkeypatch.setattr(orch._agent_pool, "release",
                        lambda a, standby=False, label="": releases.append((standby, label, a)))

    async def main():
        return await orch._execute_agent("test task", "test_label", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert ar.success, f"重派应成功, error={ar.error}"
    # 外层 finally 一次 (standby=True, 默认门控开) + failover 重派一次 (旧语义) = 2 次 release
    assert len(releases) == 2, (
        f"reset 抛异常不应阻止 release, 实际 release 次数={len(releases)}")
    assert releases[0] == (False, "", fake), "failover 内层失败路径仍旧语义"
    assert releases[1][0] is True and releases[1][1] == "test_label", \
        "默认门控开 + 成功 → 外层 standby 分支 (2026-11-20)"


class _RetryRaisesAgent:
    """首次 LLM 超时, 重派时 execute() 直接抛异常。"""

    def __init__(self):
        self.agent_id = "fake"
        self.agent_name = "fake"
        self._agent_label = "fake"
        self.call_count = 0

    def execute(self, task):
        self.call_count += 1
        if self.call_count == 1:
            return asyncio.ensure_future(self._ret(_result(
                False, error="LLM 调用超时", exit_reason="llm_timeout")))
        raise RuntimeError("重派阶段炸了")

    async def _ret(self, r):
        await asyncio.sleep(0)
        return r

    def reset(self):
        pass


def test_failover_retry_exception_does_not_bubble(monkeypatch):
    """重派 execute 抛异常 → 返回 llm_error 失败结果, 不冒泡外层通用错误。

    2026-11-02: 默认 failover max=3；本用例设 max=1 保持原「首次 + 1 次重派」断言。"""
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "1")
    import core.multi_agent_v2.orchestration.orchestrator as orch

    fake = _RetryRaisesAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("test task", "test_label", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert ar.exit_reason == "llm_error", (
        f"重派异常应记 llm_error, 实际 {ar.exit_reason!r}")
    assert "RuntimeError" in (ar.error or ""), f"error 应含异常类型, 实际 {ar.error!r}"
    assert fake.call_count == 2


# ────────────────────────────────────────────────────────────────────────
# P4 (2026-10-27 真机根因): LLM 生成的脚本写了 `timeout: 30` → 必死
#   事故 1793103390: 30s × schema 重试 3 次 ≈ 90s 白烧, 节点 failed,
#   且真实原因被 JS 桥的 error 映射吃掉 → 用户只看到 'agent failed'。
# ────────────────────────────────────────────────────────────────────────

from core.multi_agent_v2.orchestration.orchestrator import clamp_agent_timeout


def test_clamp_agent_timeout_caps_tiny_script_value(monkeypatch):
    """脚本给 timeout=30 → 钳到下限 300 (1-2 次慢 LLM 调用 + 工具)。"""
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "300")
    assert clamp_agent_timeout(30, "verify") == 300.0
    assert clamp_agent_timeout("30", "verify") == 300.0
    # 高于下限的不动
    assert clamp_agent_timeout(600, "verify") == 600.0


def test_clamp_agent_timeout_fallback_on_garbage(monkeypatch):
    """非法 timeout 值 → 回退到下限, 不抛异常。"""
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "300")
    assert clamp_agent_timeout(None, "x") == 300.0
    assert clamp_agent_timeout("abc", "x") == 300.0


def test_clamp_disabled_via_env(monkeypatch):
    """XIAOLEI_MIN_AGENT_TIMEOUT=0 → 关闭钳制 (回滚路径, 尊重调用方原值)。"""
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    assert clamp_agent_timeout(30, "verify") == 30.0


def test_timeout_branch_sets_agent_timeout_reason(monkeypatch):
    """agent 撞墙 → exit_reason=agent_timeout + error 带超时值 (可诊断)。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    class _NeverAgent:
        def __init__(self):
            self.agent_id = "fake"
            self.agent_name = "fake"
            self._agent_label = "fake"

        def execute(self, task):
            return asyncio.ensure_future(asyncio.sleep(3600))

        def reset(self):
            pass

    fake = _NeverAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("t", "slow", 0.05, {"timeout": 0.05})

    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "0")  # 只看首跑超时
    ar = asyncio.run(main())
    assert not ar.success
    assert ar.exit_reason == "agent_timeout", f"实际 {ar.exit_reason!r}"
    assert "0s" in (ar.error or "") or "超时" in (ar.error or ""), f"error={ar.error!r}"
    assert ar.diagnostic and "agent_timeout" in ar.diagnostic


def test_failover_on_agent_timeout_doubles_wall(monkeypatch):
    """agent_timeout 触发 failover, 且重派墙放宽 (×2, 封顶 600) — 同墙重派无意义。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    seen_timeouts = []

    class _FakeAgent:
        def __init__(self):
            self.agent_id = "fake"
            self.agent_name = "fake"
            self._agent_label = "fake"
            self.calls = 0

        def execute(self, task):
            self.calls += 1
            if self.calls == 1:
                return asyncio.ensure_future(self._ret(_result(
                    False, error="执行超时", exit_reason="agent_timeout")))
            return asyncio.ensure_future(self._ret(_result(
                True, output="ok", exit_reason="deliverable_complete")))

        async def _ret(self, r):
            await asyncio.sleep(0)
            return r

        def reset(self):
            pass

    fake = _FakeAgent()
    _patch_pool(monkeypatch, fake)

    real_wait_for = asyncio.wait_for

    def _spy_wait_for(aw, timeout=None):
        seen_timeouts.append(timeout)
        return real_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(orch.asyncio, "wait_for", _spy_wait_for)

    async def main():
        return await orch._execute_agent("t", "lbl", 60, {"timeout": 60})

    ar = asyncio.run(main())
    assert ar.success, f"重派应成功, error={ar.error}"
    # 第 1 次 60s, 重派放宽到 120s
    assert seen_timeouts == [60, 120], f"实际超时序列 {seen_timeouts}"


def test_timeout_does_not_burn_three_schema_retries(monkeypatch):
    """整墙超时只跑 1 次 → failover 用 2× 墙重派（默认 3 次, 共 4 次）, 不是 3×W + 重派。

    P4 事故: timeout=30 时旧实现 3×30s≈90s 白烧才报错; 换成 300s 下限后
    3×300s 会是 15 分钟。超时的"重派"职责交给 failover (带 2× 墙)。
    2026-11-02: 默认 failover max 1→3（并发 429 饿死场景），首跑 1 + 重派 3 = 4 次。
    """
    import core.multi_agent_v2.orchestration.orchestrator as orch

    class _Never:
        def __init__(self):
            self.agent_id = "fake"
            self.agent_name = "fake"
            self._agent_label = "fake"
            self.calls = 0

        def execute(self, task):
            self.calls += 1
            return asyncio.ensure_future(asyncio.sleep(3600))

        def reset(self):
            pass

    fake = _Never()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("t", "lbl", 0.05, {"timeout": 0.05})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.calls == 4, (
        f"应为 首跑 1 次 + failover 3 次 = 4 次, 实际 {fake.calls} 次 (3×W 白烧未治)")
    assert ar.exit_reason == "agent_timeout"
