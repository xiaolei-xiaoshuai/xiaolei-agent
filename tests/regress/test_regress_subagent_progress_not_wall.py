"""P1 (2026-11-15): 子代理按「进度」判生死, 不再固定总时长硬砍。

用户现场原话:
「他执行超时，然后就会判定任务错误…他没有看那个执行的进度，就判这个任务失败，
这个确实离谱啊。」

旧行为: `spawn_subagent` 里 `asyncio.wait_for(run_react_guarded(...), timeout=_SUBAGENT_TIMEOUT)`
—— 900s（或调用方传的 timeout）一到就砍, **哪怕它一直在读文件 / 写文件**。
Hermes 没有墙钟总时长, 只按进度判生死（空闲 450s / 工具在飞 1200s）。

新行为: 只要 `_touch_agent_activity` 持续刷新活动戳（LLM 成功回复 / 工具批成功 /
工具批起跑 / mailbox 到达）就一直续命; 只有「连续无产出」或「撞绝对上限」才砍。
`XIAOLEI_SUBAGENT_STALL_MS<=0` 回滚旧的固定墙（整条链路可退）。

守卫点:
  ① `_wait_subagent_liveness` 三态语义（ok / stall / cap）与两级窗口;
  ② `spawn_subagent` 端到端: 持续产出 → 超过 timeout 预算也不被杀;
  ③ 回滚开关: 关掉进度判生死 → 恢复固定墙（超时即砍）;
  ④ 判死文案说清是「无产出 / 撞上限」, 不是「任务太大」;
  ⑤ react_core 接线: `activity_ref` / `busy_ref` 真的被刷。
"""

import asyncio
import time

import pytest

from core.multi_agent_v2.agents.subagent import spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.types import AgentProfile


# ── 基础设施（复用 mechanical_fallback 守卫的 hermetic 写法）──────────────


class _FakeSession:
    def __init__(self, sid: str):
        self.session_id = sid
        self.state = "pending"
        self.error = ""
        self.result = ""
        self.phase = "exploring"
        self.task = ""
        self.profile = AgentProfile.GENERAL
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}
        self.parent_id = ""


class _FakeSessionManager:
    def __init__(self):
        self._n = 0

    def create(self, **kwargs):
        self._n += 1
        return _FakeSession(f"fake_{self._n}")

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


@pytest.fixture()
def hermetic(monkeypatch, tmp_path):
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())
    from core.memory import session_db_standard as _sds
    monkeypatch.setattr(_sds, "safe_record_message", lambda *a, **k: False)
    # 外层 executor / 工具白名单与本测试无关, 失败也不该冒泡
    monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS", "450")
    return monkeypatch


def _run(coro):
    return asyncio.run(coro)


# ── ① 看门狗三态 ────────────────────────────────────────────────────────


class TestLivenessWatchdog:
    def test_task_done_returns_ok(self):
        async def _go():
            async def _quick():
                return "done"

            t = asyncio.ensure_future(_quick())
            return await spawn_mod._wait_subagent_liveness(
                t, start=time.monotonic(), label="x", activity_ref=[time.monotonic()],
            )

        assert _run(_go()) == "ok"

    def test_persistent_progress_keeps_alive(self, monkeypatch):
        """持续产出 → 总时长超过窗口也不判死（这就是用户的诉求）。"""
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS", "0.4")
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS_CAP", "0")

        async def _go():
            ref = [time.monotonic()]

            async def _worker():
                for _ in range(12):  # 1.2s 总时长 >> 0.4s 窗口
                    ref[0] = time.monotonic()
                    await asyncio.sleep(0.1)
                return "ok"

            t = asyncio.ensure_future(_worker())
            return await spawn_mod._wait_subagent_liveness(
                t, start=time.monotonic(), label="x", activity_ref=ref,
            )

        assert _run(_go()) == "ok", "持续产出的子代理被窗口误杀"

    def test_no_progress_returns_stall(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS", "0.3")
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS_CAP", "0")

        async def _go():
            ref = [time.monotonic()]  # 之后再不刷新 = 卡死

            async def _hang():
                await asyncio.sleep(5)

            t = asyncio.ensure_future(_hang())
            try:
                return await spawn_mod._wait_subagent_liveness(
                    t, start=time.monotonic(), label="x", activity_ref=ref,
                )
            finally:
                t.cancel()

        assert _run(_go()) == "stall"

    def test_tool_in_flight_uses_wider_window(self, monkeypatch):
        """工具在飞时用更宽窗口：450s 空闲窗不会把跑满 600s 预算的命令砍掉。"""
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS", "0.3")
        monkeypatch.setenv("XIAOLEI_SUBAGENT_TOOL_STALL_MS", "5")
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS_CAP", "0")

        async def _go():
            ref = [time.monotonic()]
            busy = [time.monotonic()]  # 工具在飞

            async def _long_tool():
                await asyncio.sleep(0.9)  # > 空闲窗 0.3s, < 在飞窗 5s
                return "ok"

            t = asyncio.ensure_future(_long_tool())
            return await spawn_mod._wait_subagent_liveness(
                t, start=time.monotonic(), label="x",
                activity_ref=ref, busy_ref=busy,
            )

        assert _run(_go()) == "ok", "工具在飞时被空闲窗口误杀"

    def test_absolute_cap_returns_cap(self, monkeypatch):
        """绝对上限仍然兜底（防真挂死烧额度）。"""
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS", "60")
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS_CAP", "0.4")

        async def _go():
            async def _forever():
                await asyncio.sleep(10)

            t = asyncio.ensure_future(_forever())
            try:
                return await spawn_mod._wait_subagent_liveness(
                    t, start=time.monotonic(), label="x",
                    activity_ref=[time.monotonic()],
                )
            finally:
                t.cancel()

        assert _run(_go()) == "cap"


# ── ② / ③ spawn 端到端：进度优先 vs 回滚固定墙 ─────────────────────────


def _fake_producing(**kw):
    """持续产出 2s（> timeout 预算 1s），最后成功返回。"""
    activity_ref = kw.get("activity_ref")

    async def _run_fake():
        for _ in range(10):
            if activity_ref is not None:
                activity_ref[0] = time.monotonic()
            await asyncio.sleep(0.2)
        return {
            "success": True,
            "answer": "done",
            "exit_reason": "completed_with_answer",
            "iterations": 1,
            "tool_results": [],
        }

    return _run_fake()


def test_producing_subagent_survives_budget(hermetic):
    """超时预算 1s，但子代理一直有产出 → 不该被杀（旧行为必杀）。"""
    import core.multi_agent_v2.agents.react_core as rc

    hermetic.setattr(rc, "run_react_guarded", _fake_producing)
    hermetic.setattr(spawn_mod, "_SUBAGENT_TIMEOUT", 1)

    _t0 = time.monotonic()
    out = _run(spawn_mod.spawn_subagent("短任务", timeout=1))
    _elapsed = time.monotonic() - _t0

    assert out["success"] is True, f"持续产出的子代理被预算砍了: {out}"
    assert _elapsed > 1.0, "用例本身没跑到预算之外，断言无意义"


def test_stalled_subagent_killed_with_honest_reason(hermetic):
    """真卡死（不刷新活动戳）→ 判死，且文案说「无产出」而不是「任务太大」。"""
    import core.multi_agent_v2.agents.react_core as rc

    async def _fake_stall(**kw):
        await asyncio.sleep(30)

    hermetic.setattr(rc, "run_react_guarded", _fake_stall)
    hermetic.setenv("XIAOLEI_SUBAGENT_STALL_MS", "0.3")
    hermetic.setenv("XIAOLEI_SUBAGENT_STALL_MS_CAP", "0")
    hermetic.setattr(spawn_mod, "_SUBAGENT_TIMEOUT", 60)

    out = _run(spawn_mod.spawn_subagent("短任务", timeout=60))

    assert out["success"] is False
    assert out["state"] == "error"
    assert "无产出" in out["error"], f"判死文案没说清原因: {out['error']!r}"


def test_rollback_env_restores_fixed_wall(hermetic):
    """`XIAOLEI_SUBAGENT_STALL_MS=0` → 回滚固定墙：超时预算即砍（老行为）。"""
    import core.multi_agent_v2.agents.react_core as rc

    hermetic.setattr(rc, "run_react_guarded", _fake_producing)
    hermetic.setenv("XIAOLEI_SUBAGENT_STALL_MS", "0")
    hermetic.setattr(spawn_mod, "_SUBAGENT_TIMEOUT", 1)

    out = _run(spawn_mod.spawn_subagent("短任务", timeout=1))

    assert out["success"] is False, "回滚路径应恢复「预算到点即砍」"
    assert "超时" in out["error"]


# ── ⑤ react_core 接线：ref 真的被刷 ────────────────────────────────────


class TestReactCoreWiring:
    def test_run_react_seeds_and_touches_activity_ref(self):
        import core.multi_agent_v2.agents.react_core as rc

        ref = [0.0]
        busy = [123.0]

        class _Ctx:
            _is_subagent = True

        ctx = _Ctx()
        # 模拟 run_react 的入口段（不跑整个主循环）
        ref[0] = time.monotonic()
        ctx._activity_ref = ref
        busy[0] = 0.0
        ctx._busy_ref = busy

        before = ref[0]
        time.sleep(0.01)
        rc._touch_agent_activity(ctx)

        assert ref[0] > before, "活动戳没刷到外部 activity_ref"
        assert ctx._last_activity_ts == pytest.approx(ref[0])

    def test_signature_accepts_refs(self):
        import inspect
        import core.multi_agent_v2.agents.react_core as rc

        params = inspect.signature(rc.run_react).parameters
        assert "activity_ref" in params
        assert "busy_ref" in params


class TestExecutorGuardNotANewWall:
    """外层兜底绳不许变成新的固定墙（否则 P1 等于换个位置重犯旧 bug）。

    `task(timeout=600)` 的 600 现在是**软预算**；子代理可以凭进度跑到
    `XIAOLEI_SUBAGENT_STALL_MS_CAP`（默认 3600s）。外层等待必须 ≥ 判死上限，
    否则子代理还在产出就被 executor 砍掉，报「工具 task 执行超时」。
    """

    def test_task_guard_covers_liveness_cap(self, monkeypatch):
        from core.multi_agent_v2.agents import tool_executor as te

        monkeypatch.delenv("XIAOLEI_SUBAGENT_STALL_MS", raising=False)
        monkeypatch.delenv("XIAOLEI_SUBAGENT_STALL_MS_CAP", raising=False)
        guard = te._subagent_outer_guard("task")
        # 3600s 上限 + 2×60s 余量
        assert guard >= 3600, f"task 兜底绳 {guard}s 短于判死上限, 会变成新固定墙"
        assert guard > 600, "外层不能停在模型填的 600s 上"

    def test_orchestrate_guard_covers_waves(self, monkeypatch):
        from core.multi_agent_v2.agents import tool_executor as te

        monkeypatch.delenv("XIAOLEI_SUBAGENT_STALL_MS", raising=False)
        monkeypatch.delenv("XIAOLEI_SUBAGENT_STALL_MS_CAP", raising=False)
        assert te._subagent_outer_guard("orchestrate") >= 3600 * 4

    def test_rollback_env_back_to_old_wall(self, monkeypatch):
        from core.multi_agent_v2.agents import tool_executor as te
        from core.multi_agent_v2.agents.subagent import spawn as sm

        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS", "0")
        monkeypatch.setattr(sm, "_SUBAGENT_TIMEOUT", 900)
        assert te._subagent_outer_guard("task") == 900 + 2 * sm._SUBAGENT_TIMEOUT_MARGIN

    def test_registered_backstop_still_derived_from_single_source(self, monkeypatch):
        """`TOOL_TIMEOUTS`（模型漏填 timeout 时的默认）仍是单一来源推导，不许裸字面量。"""
        from core.multi_agent_v2.agents import tool_executor as te
        from core.multi_agent_v2.agents.subagent.spawn import (
            _SUBAGENT_TIMEOUT, _SUBAGENT_TIMEOUT_MARGIN,
        )
        assert te.TOOL_TIMEOUTS["task"] == _SUBAGENT_TIMEOUT + 2 * _SUBAGENT_TIMEOUT_MARGIN
        assert te.TOOL_TIMEOUTS["orchestrate"] == _SUBAGENT_TIMEOUT * 4 + 2 * _SUBAGENT_TIMEOUT_MARGIN
