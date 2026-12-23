# tests/regress/test_regress_m9_cancel_registry.py
"""M9 验收守卫 — 外层/兜底超时必须合成带 state/partial 的取消结果, 注册表不泄漏。

根因: tool_handler._handle_task 外层 asyncio.wait_for 到点时 spawn_subagent 已被
CancelledError 掐断 (CancelledError 是 BaseException, spawn 的 except Exception
接不住) → 只回裸 "<task_error>执行超时</task_error>", 既无 session_id/state/partial,
session 还永远停在 running; tool_executor 420s 兜底绳同病。
修复: core/multi_agent_v2/agents/subagent/cancel_registry.py (call_key→session
注册表 + synthesize_canceled_result) + tool_handler.py _handle_task/_handle_orchestrate
(注入/合成/释放) + tool_executor.py (注入 _cancel_key/兜底合成) + spawn.py
(登记/终态释放/interrupt 软标记)。

验收 (2026-10-04 OpenCode 对比计划 Phase 3 M9, 对齐 agent.go:117-152):
"超时/中断合成 canceled 工具结果 (state/partial/trigger), 注册表无泄漏。"

覆盖:
1. handler 外层超时 → trigger=outer_timeout + state=interrupted + partial
   {rounds_done,phase,error} + SQLite 终态回写（C10 2026-11-18 退役, 零 upsert）
   + 注册表清空
2. handler 外层超时 (会话尚未登记) → state=unknown, 不抛, 注册表清空
3. executor 420s 兜底超时 → trigger=executor_guard, 凭 args._cancel_key 找回会话
4. CancelRegistry 生命周期: call/session/release 幂等, 任意顺序不泄漏
5. mark_cancel_requested: 未知 key → False; 已登记 → 合成结果 canceled=True+原因

hermetic: 无真实 LLM/真实 DB — FakeSessionManager + FakeDB + 挂起的假 do_task/chain。
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

import core.multi_agent_v2.agents.subagent.tool_handler as th_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
import core.multi_agent_v2.agents.subagent.types as subagent_types
import core.multi_agent_v2.agents.tool_executor as tool_exec
import core.memory.session_db_standard as sdb_mod
from core.multi_agent_v2.agents.subagent.cancel_registry import (
    CancelRegistry,
    register_call,
    register_session,
)


class _FakeSession:
    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = ""
        self.result = ""
        self.error = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}
        self.parent_session_id = ""


class _FakeSessionManager:
    artifacts_dir = ""

    def __init__(self):
        self._n = 0
        self._sessions = {}

    def create(self, **kwargs):
        self._n += 1
        sess = _FakeSession(f"m9_fake_{self._n}")
        self._sessions[sess.session_id] = sess
        return sess

    def get(self, sid):
        return self._sessions.get(sid)

    def _save_session(self, session):
        self._sessions[session.session_id] = session


class _FakeDB:
    """记录 upsert 调用, 充当 StandardSessionDB 替身 (绝不碰真库)。"""
    upserts = []

    def __init__(self, *a, **k):
        pass

    def upsert(self, sid, status="", parent_id=None, lifecycle_flags=None,
               model_config=None, meta=None):
        _FakeDB.upserts.append({"sid": sid, "status": status, "meta": meta or {}})


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """每个用例前后清空单例注册表 + 重置 FakeDB 记录 — 用例间零串扰。"""
    from core.multi_agent_v2.agents.subagent.cancel_registry import _registry
    _registry._by_call.clear()
    _registry._by_session.clear()
    _FakeDB.upserts.clear()
    yield
    _registry._by_call.clear()
    _registry._by_session.clear()
    _FakeDB.upserts.clear()


def _run(coro):
    return asyncio.run(coro)


class TestHandlerOuterTimeoutSynth:
    def test_outer_timeout_synthesizes_state_and_partial(self, monkeypatch):
        """1: 外层超时 → 合成 interrupted+partial, 会话补终态, 注册表清空。"""
        mgr = _FakeSessionManager()

        async def fake_do_task(**kw):
            sess = mgr.create()
            sess.state = "running"
            sess.phase = "acting"
            sess.metadata["rounds_done"] = 4  # M6 检查点模拟
            register_session(sess.session_id, call_key=kw.get("cancel_key", ""))
            await asyncio.sleep(30)  # 永远等不到 — 外层 wait_for 先到
            return {"success": True, "session_id": sess.session_id}

        monkeypatch.setattr(spawn_mod, "task", fake_do_task)
        monkeypatch.setattr(spawn_mod, "_SUBAGENT_TIMEOUT", 1)
        monkeypatch.setattr(spawn_mod, "_SUBAGENT_TIMEOUT_MARGIN", 0)
        monkeypatch.setattr(subagent_types, "get_session_manager", lambda: mgr)
        monkeypatch.setattr(sdb_mod, "StandardSessionDB", _FakeDB)

        res = _run(th_mod._handle_task({"prompt": "M9 探针任务"}))

        assert res["success"] is False
        assert res["trigger"] == "outer_timeout"
        assert res["state"] == "interrupted", f"超时合成必须给真实 state: {res}"
        assert res["session_id"].startswith("m9_fake_")
        assert res["partial"], f"超时合成必须带 partial 断点: {res}"
        assert res["partial"]["rounds_done"] == 4
        assert res["partial"]["phase"] == "acting"
        assert "执行超时" in res["partial"]["error"]
        assert res["canceled"] is False
        assert '<task_error state="interrupted" trigger="outer_timeout">' in res["output"]
        assert "<partial>" in res["output"] and "</partial>" in res["output"]
        # 会话本身补成终态 (防永远 running) —— C10: SQLite 终态回写退役
        sess = mgr.get(res["session_id"])
        assert sess.state == "interrupted"
        assert sess.metadata.get("partial")
        # C10 (2026-11-18) 迁移（原断言 any(u["status"]=="interrupted" for u in _FakeDB.upserts)）：
        # agent 流水 SQLite 终态回写退役 —— 零 upsert, 终态只留会话对象 + M6 JSON。
        assert _FakeDB.upserts == []
        # 注册表无泄漏
        from core.multi_agent_v2.agents.subagent.cancel_registry import _registry
        assert _registry.entry_count() == 0
        assert _registry.active_session_ids() == []

    def test_outer_timeout_without_session_still_structured(self, monkeypatch):
        """2: 会话还没登记就超时 → state=unknown, 不抛, 注册表仍清空。"""

        async def fake_do_task(**kw):
            await asyncio.sleep(30)  # 不登记会话

        monkeypatch.setattr(spawn_mod, "task", fake_do_task)
        monkeypatch.setattr(spawn_mod, "_SUBAGENT_TIMEOUT", 1)
        monkeypatch.setattr(spawn_mod, "_SUBAGENT_TIMEOUT_MARGIN", 0)

        res = _run(th_mod._handle_task({"prompt": "无会话探针"}))

        assert res["success"] is False
        assert res["trigger"] == "outer_timeout"
        assert res["state"] == "unknown"
        assert "session=(尚未创建)" in res["output"]
        from core.multi_agent_v2.agents.subagent.cancel_registry import _registry
        assert _registry.entry_count() == 0
        assert _registry.active_session_ids() == []


class TestExecutorGuardSynth:
    def test_executor_guard_recovers_session_via_cancel_key(self, monkeypatch):
        """3: handler 挂死 → executor 兜底凭 _cancel_key 合成 executor_guard 结果。"""
        mgr = _FakeSessionManager()
        ck = "guardkey01"
        # 模拟: handler 已 register_call, spawn 已 register_session, 之后双双挂死
        register_call(ck)
        sess = mgr.create()
        sess.state = "running"
        sess.phase = "exploring"
        sess.metadata["rounds_done"] = 7
        register_session(sess.session_id, call_key=ck)
        monkeypatch.setattr(subagent_types, "get_session_manager", lambda: mgr)
        monkeypatch.setattr(sdb_mod, "StandardSessionDB", _FakeDB)
        monkeypatch.setitem(tool_exec.TOOL_TIMEOUTS, "task", 0.2)
        # 2026-11-15 (P1 语义换防, 用例不删): 兜底绳不再拿模型填的 timeout 当数字,
        # 而是按 spawn 判死上限推导 (`_subagent_wall_cap() + 2×MARGIN`) —— 否则子代理
        # 还在产出时外层 600s 先到点, 就是新的固定墙。本用例要验的是「handler 挂死时
        # 兜底绳仍能凭 _cancel_key 合成结构化结果」, 所以把推导出的上限一起压小;
        # 断言本身(trigger/state/partial/注册表清空)完全不变。
        monkeypatch.setattr(spawn_mod, "_subagent_wall_cap", lambda: 0.1)
        monkeypatch.setattr(spawn_mod, "_SUBAGENT_TIMEOUT_MARGIN", 0)

        class _HangingChain:
            async def on_wrap_tool_call(self, ctx, tool_args):
                await asyncio.sleep(30)

        tc = {"function": {"name": "task",
                           "arguments": json.dumps({"prompt": "x", "_cancel_key": ck, "timeout": 0.2})}}
        out = _run(tool_exec.execute_tool_call(
            tc, chain=_HangingChain(), ctx=SimpleNamespace(user_id="", _session_id="")))

        assert out["quality"] == "timeout"
        assert out["success"] is False
        res = out["result"]
        assert res["trigger"] == "executor_guard"
        assert res["state"] == "interrupted"
        assert res["session_id"] == sess.session_id
        assert res["partial"]["rounds_done"] == 7
        assert "执行超时" in res["partial"]["error"] or "兜底超时" in res["partial"]["error"]
        assert mgr.get(sess.session_id).state == "interrupted"
        from core.multi_agent_v2.agents.subagent.cancel_registry import _registry
        assert _registry.entry_count() == 0
        assert _registry.active_session_ids() == []


class TestCancelRegistryLifecycle:
    def test_call_session_release_no_leak(self):
        """4a: register_call → register_session → release_call → release_session
        任意顺序 + 重复调用都不泄漏、不抛。"""
        reg = CancelRegistry()
        key = reg.register_call("")
        assert key, "空 call_key 必须自动生成"
        assert reg.register_call(key) == key, "同 key 重复登记幂等"

        reg.register_session("s1", call_key=key, handle=None)
        assert reg.entry_count() == 1
        assert reg.active_session_ids() == ["s1"]

        reg.release_call(key)
        reg.release_call(key)  # 幂等
        # 调用方已走但会话仍活跃 → entry 必须保留 (兜底绳还要查)
        assert reg.entry_count() == 1
        assert reg.active_session_ids() == ["s1"]

        reg.release_session("s1")
        reg.release_session("s1")  # 幂等
        assert reg.entry_count() == 0
        assert reg.active_session_ids() == []

    def test_standalone_session_without_call_key(self):
        """4b: 无 call_key 的独立会话登记 → 只进 session 索引, 释放后干净。"""
        reg = CancelRegistry()
        reg.register_session("solo")
        assert reg.active_session_ids() == ["solo"]
        assert reg.entry_count() == 0  # 无 call_key 不进 _by_call
        reg.release_session("solo")
        assert reg.active_session_ids() == []

    def test_mark_cancel_requested_flows_into_synth(self):
        """5: interrupt 的软标记 → 合成结果 canceled=True + 原因可见。"""
        reg = CancelRegistry()
        assert reg.mark_cancel_requested("never_registered") is False

        key = reg.register_call("")
        reg.register_session("s5", call_key=key)
        assert reg.mark_cancel_requested("s5", reason="用户中断") is True

        out = reg.synthesize_canceled_result(
            key, trigger="cancel_requested", detail="已请求取消")
        assert out["canceled"] is True
        assert "用户中断" in out["error"]
        assert reg.entry_count() == 0

    def test_synthesize_unknown_key_is_structured(self):
        """5b: 查无 call_key 也返回结构化 dict, 不抛。"""
        reg = CancelRegistry()
        out = reg.synthesize_canceled_result("nope123")
        assert out["success"] is False
        assert out["state"] == "unknown"
        assert out["trigger"] == "outer_timeout"
