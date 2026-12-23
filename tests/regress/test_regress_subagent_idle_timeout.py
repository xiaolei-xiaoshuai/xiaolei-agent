"""子代理空闲看门狗 idle timeout 部分结果/续接 回归守卫。

根因: 子代理 60s 无有效活动被 run_react 空闲看门狗掐断 (exit_reason=subagent_idle_timeout)
后, spawn_subagent 把整段会话标死 state="error", 主代理看不到"做到哪一步了", 只能重做。
修复: spawn.py idle 分支落 state="idle_timeout" + metadata["partial"] 断点 (phase/rounds_done/error),
tool_handler.py 把 partial 挂进返回 dict 供主代理续接; phase_machine 把该 reason 归 PHASE_BLOCKED。

守卫点:
1. _SUBAGENT_IDLE_TIMEOUT == 60 (spawn.py)
2. "subagent_idle_timeout" 在 phase_machine._PHASE_TARGETS 且 → PHASE_BLOCKED
3. spawn.py 源码含 idle_timeout 状态处理分支
4. tool_handler._handle_task 把 metadata["partial"] 透传给主代理 (M4: 不限 idle_timeout,
   硬超时/异常的 state=error 断点同样透传 — 见 2026-10-04 OpenCode 对比计划 M3/M4)
"""
import inspect

from core.multi_agent_v2.agents.subagent import spawn as spawn_mod
from core.multi_agent_v2.agents.subagent import tool_handler as th_mod
from core.multi_agent_v2.agents.subagent.phase_machine import (
    PHASE_BLOCKED,
    _PHASE_TARGETS,
)


class TestIdleTimeoutConstant:
    def test_subagent_idle_timeout_is_60(self):
        assert spawn_mod._SUBAGENT_IDLE_TIMEOUT == 60


class TestPhaseMachineMapping:
    def test_idle_timeout_reason_maps_to_blocked(self):
        assert "subagent_idle_timeout" in _PHASE_TARGETS
        assert _PHASE_TARGETS["subagent_idle_timeout"] == PHASE_BLOCKED

    def test_next_phase_walks_to_blocked(self):
        from core.multi_agent_v2.agents.subagent.phase_machine import next_phase
        assert next_phase("acting", "subagent_idle_timeout") == PHASE_BLOCKED


class TestSpawnIdleBranch:
    def test_spawn_source_has_idle_timeout_state(self):
        src = inspect.getsource(spawn_mod.spawn_subagent)
        assert '"idle_timeout"' in src
        assert '"partial"' in src or "'partial'" in src
        # idle 分支必须在硬超时分支之前判定 exit_reason (run_react 正常返回的路径)
        assert 'result.get("exit_reason") == "subagent_idle_timeout"' in src

    def test_spawn_idle_branch_sets_error_and_metadata(self):
        src = inspect.getsource(spawn_mod.spawn_subagent)
        assert "session.state = \"idle_timeout\"" in src
        assert "session.metadata[\"_idle_partial\"]" in src
        # phase 回填 + 最终 partial 落在 metadata["partial"]
        assert "session.metadata.pop(\"_idle_partial\"" in src
        assert "session.metadata[\"partial\"]" in src

    def test_hard_timeout_still_sets_error_state(self):
        src = inspect.getsource(spawn_mod.spawn_subagent)
        # 2026-11-15 (P1) 语义迁移: 超时不再等于「执行满 N 秒」—— 默认是 stall
        # 看门狗判「连续无产出 / 撞绝对上限」, 文案如实透传原因; 固定墙超时的
        # 兜底文案保留。断言保留原意（硬超时分支必须落 error state + 明确超时文案）。
        assert 'session.error = str(_to) or f"子代理执行超时 ({_inner_timeout}s)"' in src or \
            'session.error = f"子代理执行超时 ({_inner_timeout}s)"' in src
        assert 'session.state = "error"' in src


class TestToolHandlerPartialPassthrough:
    def test_handle_task_returns_partial_on_idle_timeout(self, monkeypatch):
        """模拟 spawn 侧 idle 结果 + 会话管理器里的 idle_timeout 态 → 返回 dict 带 partial。"""
        _fake_session = None

        class _FakeSess:
            session_id = "s_idle_1"
            state = "idle_timeout"
            metadata = {"partial": {"phase": "acting", "rounds_done": 3,
                                    "error": "子代理 60s 无有效活动 (idle timeout)"}}

        _fake_session = _FakeSess()

        class _FakeSm:
            def get(self, sid):
                return _fake_session if sid == "s_idle_1" else None

        async def _fake_do_task(**kw):
            return {"success": False, "session_id": "s_idle_1",
                    "error": "子代理 60s 无有效活动 (idle timeout)", "output": ""}

        monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSm())
        monkeypatch.setattr(spawn_mod, "task", _fake_do_task)

        import asyncio
        out = asyncio.run(th_mod._handle_task({"description": "d", "prompt": "p",
                                                "subagent_type": "general"}))
        assert out.get("partial") is not None
        assert out["partial"]["phase"] == "acting"
        assert out["partial"]["rounds_done"] == 3
        assert "idle timeout" in out["partial"]["error"]

    def test_handle_task_no_partial_when_completed(self, monkeypatch):
        class _FakeSess:
            session_id = "s_ok_1"
            state = "completed"
            metadata = {}

        class _FakeSm:
            def get(self, sid):
                return _FakeSess()

        async def _fake_do_task(**kw):
            return {"success": True, "session_id": "s_ok_1", "error": "",
                    "output": "done"}

        monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSm())
        monkeypatch.setattr(spawn_mod, "task", _fake_do_task)

        import asyncio
        out = asyncio.run(th_mod._handle_task({"description": "d", "prompt": "p",
                                                "subagent_type": "general"}))
        assert "partial" not in out
        assert out["success"] is True

    def test_handle_task_source_has_partial_key(self):
        src = inspect.getsource(th_mod._handle_task)
        assert 'result["partial"]' in src
        # M4: 透传不再按 state 门控 — M3 让硬超时/异常也落 metadata["partial"],
        # 只在 idle_timeout 才透传等于把那两类断点掐死在 handler 门口。
        assert '_sess.metadata.get("partial")' in src
        assert '"idle_timeout"' not in src, "partial 透传不得再按 idle_timeout 状态门控"

    def test_handle_task_passes_partial_for_error_state(self, monkeypatch):
        """M4: 非 idle 的失败态 (硬超时/异常 → state=error) 的 partial 同样必须透传。"""
        class _FakeSess:
            session_id = "s_err_1"
            state = "error"
            metadata = {"partial": {"phase": "blocked", "rounds_done": 5,
                                    "error": "子代理执行超时 (300s)"}}

        class _FakeSm:
            def get(self, sid):
                return _FakeSess()

        async def _fake_do_task(**kw):
            return {"success": False, "session_id": "s_err_1",
                    "error": "子代理执行超时 (300s)", "output": "部分产出"}

        monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSm())
        monkeypatch.setattr(spawn_mod, "task", _fake_do_task)

        import asyncio
        out = asyncio.run(th_mod._handle_task({"description": "d", "prompt": "p",
                                                "subagent_type": "general"}))
        assert out.get("success") is False
        assert out["partial"]["phase"] == "blocked"
        assert out["partial"]["rounds_done"] == 5
        assert out.get("output") == "部分产出", "M3: 硬超时已产出的输出不得丢"
