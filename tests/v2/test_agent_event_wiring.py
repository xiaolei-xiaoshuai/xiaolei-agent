"""阶段 A.2 接线测试 — publish 点真接到事件总线 (executor/spawn/followup/interrupt/react_core)。

全 hermetic: chain/ctx 内存替身, spawn 的 run_react 全 mock, react_core 走
test_react_core_mock 同款 router/registry mock; 无 LLM / 无网络 / 无生产目录写。
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.events import (
    MAIN_AGENT_SID,
    EventKind,
    get_event_bus,
)
from core.multi_agent_v2.agents.subagent.types import AgentProfile
from core.multi_agent_v2.agents.tool_executor import execute_tool_call


# ── 1. tool_executor: execute_tool_call 包裹层 ──

class _OkChain:
    async def on_wrap_tool_call(self, ctx, tool_args):
        return {"success": True, "result": {"content": "ok"}}


class _Ctx:
    _is_subagent = False
    task_description = "接线探针"


def test_execute_tool_call_publishes_start_and_end():
    bus = get_event_bus()
    bus.reset()
    tc = {"function": {"name": "read_file",
                       "arguments": '{"path": "/tmp/x/y.py"}'}}
    result = asyncio.run(execute_tool_call(
        tc, chain=_OkChain(), ctx=_Ctx(), tool_defs=[]))
    assert result["success"] is True
    events = bus.drain_recent(10)
    assert [e.kind for e in events] == [EventKind.TOOL_START, EventKind.TOOL_END]
    start, end = events
    assert start.agent_sid == MAIN_AGENT_SID
    assert start.data["tool"] == "read_file"
    assert "y.py" in start.data["args_summary"]
    assert end.data["tool"] == "read_file"
    assert end.data["ok"] is True
    bus.reset()


# ── 2. spawn: STATE(running) / RESULT(终态) ──

class _FakeSession:
    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = "exploring"
        self.result = ""
        self.error = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}


class _FakeSessionManager:
    artifacts_dir = ""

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
def hermetic(monkeypatch):
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())
    return monkeypatch


def test_spawn_publishes_state_and_error_result(hermetic):
    bus = get_event_bus()
    bus.reset()

    async def boom(**kw):
        raise RuntimeError("probe exploded")

    hermetic.setattr(react_mod, "run_react", boom)
    out = asyncio.run(spawn_mod.spawn_subagent(
        "接线探针", profile=AgentProfile.GENERAL, timeout=5))
    assert out["success"] is False

    events = bus.drain_recent(50)
    state_ev = next(e for e in events if e.kind == EventKind.STATE)
    result_ev = next(e for e in events if e.kind == EventKind.RESULT)
    assert state_ev.agent_sid == out["session_id"]
    assert state_ev.agent_label == AgentProfile.GENERAL.value
    assert state_ev.data["state"] == "running"
    assert result_ev.agent_sid == out["session_id"]
    assert result_ev.data["success"] is False
    assert result_ev.data["state"] == "error"
    assert isinstance(result_ev.data["files"], list)
    bus.reset()


def test_spawn_publishes_success_result(hermetic):
    bus = get_event_bus()
    bus.reset()

    async def ok(**kw):
        return {"answer": "完成", "success": True, "iterations": 1,
                "tool_results": []}

    hermetic.setattr(react_mod, "run_react", ok)
    out = asyncio.run(spawn_mod.spawn_subagent(
        "短探针", profile=AgentProfile.GENERAL, timeout=5))
    assert out["success"] is True

    events = bus.drain_recent(50)
    result_ev = next(e for e in events if e.kind == EventKind.RESULT)
    assert result_ev.agent_sid == out["session_id"]
    assert result_ev.data["success"] is True
    assert result_ev.data["state"] == "completed"
    assert isinstance(result_ev.data["files"], list)
    bus.reset()


# ── 3. followup_task / interrupt_agent: MESSAGE ──

def test_followup_publishes_message(hermetic):
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    bus = get_event_bus()
    bus.reset()
    sid = "fake_bg_fu_1"
    _mb.get_mailbox(sid)  # 注册 → is_mailbox_session=True
    try:
        out = asyncio.run(spawn_mod.followup_task(
            sid, "补一条: 再看下测试", trigger=False))
        assert out["success"] is True
        events = bus.drain_recent(10)
        msg_ev = next(e for e in events if e.kind == EventKind.MESSAGE)
        assert msg_ev.agent_sid == sid
        assert msg_ev.data["author"] == "root"
        assert "补一条" in msg_ev.data["text"]
        assert msg_ev.data["delivery"] == "message"
    finally:
        _mb.release_mailbox(sid)
        bus.reset()


def test_interrupt_publishes_message(hermetic):
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    bus = get_event_bus()
    bus.reset()
    sid = "fake_bg_int_1"
    _mb.get_mailbox(sid)
    try:
        out = asyncio.run(spawn_mod.interrupt_agent(sid, reason="测试打断"))
        assert out["success"] is True
        events = bus.drain_recent(10)
        msg_ev = next(e for e in events if e.kind == EventKind.MESSAGE)
        assert msg_ev.agent_sid == sid
        assert "interrupt" in msg_ev.data["text"]
        assert msg_ev.data["delivery"] == "interrupt"
    finally:
        _mb.release_mailbox(sid)
        bus.reset()


# ── 4. react_core: 轮末 PHASE/ROUND ──

def _make_router(replies):
    """Mock LLM router — 与 test_react_core_mock._make_router 同款。"""
    from core.engine.llm_backend import LLMResponse, _StreamReply
    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    it = iter(replies)

    async def _chat_stream(messages, **kwargs):
        text = next(it, "done")
        return LLMResponse(content=text, tool_calls=None)

    async def _stream_compat(messages, **kwargs):
        text = next(it, "done")
        reply = _StreamReply(text)
        reply.truncated = False
        return reply

    router.chat_structured_stream = AsyncMock(side_effect=_chat_stream)
    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    router.chat_structured = AsyncMock(
        side_effect=lambda msgs, **kw: LLMResponse(content=next(it, "done"),
                                                    truncated=False))
    router.chat = AsyncMock(side_effect=lambda msgs, **kw: next(it, "done"))
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")
    return router


def _make_reg():
    """Minimal ToolRegistry — 与 test_react_core_mock._make_reg 同款。"""
    from core.multi_agent_v2.tools.tool_registry import ToolDefinition, ToolRegistry
    reg = ToolRegistry()
    params = {"type": "object", "properties": {"path": {"type": "string"}},
              "required": ["path"]}
    for name in ("read_file", "write_file"):
        reg._tools[name] = ToolDefinition(
            name=name, tool_name=name, server="__builtin__",
            description=f"Tool {name}", parameters=params,
            handler=AsyncMock(return_value={"ok": True}),
        )
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))
    return reg


@pytest.mark.asyncio
async def test_run_react_round_end_publishes_phase_and_round():
    reg = _make_reg()
    patches = [
        patch("core.engine.llm_backend.get_llm_router"),
        patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry",
              return_value=reg),
        patch("core.multi_agent_v2.agents.react_core.ReActCoreMiddleware.on_start",
              new=AsyncMock()),
    ]
    for p in patches:
        p.start()
    try:
        import core.engine.llm_backend as _lb
        import core.multi_agent_v2.agents.react_core as _rc
        _lb.get_llm_router.return_value = _make_router([
            "分析项目任务",                     # plan take1
            "步骤|分析|read_file",              # plan take2
            "## 项目分析\n\n这是一个测试项目\n## 总结\n项目结构清晰",
        ])
        _rc.ReActCoreMiddleware.on_start.side_effect = lambda ctx: setattr(
            ctx, "_tool_cache", list(reg._tools.values())) or None

        bus = get_event_bus()
        bus.reset()
        result = await react_mod.run_react("analyze")
        assert result is not None

        events = bus.drain_recent(50)
        rounds = [e for e in events if e.kind == EventKind.ROUND]
        phases = [e for e in events if e.kind == EventKind.PHASE]
        assert rounds, "轮末必须发 ROUND 事件"
        assert phases, "轮末必须发 PHASE 事件"
        assert all(e.agent_sid == MAIN_AGENT_SID for e in rounds)
        assert rounds[0].data["rounds_done"] >= 1
        assert "max" in rounds[0].data
        assert "phase" in phases[0].data
        bus.reset()
    finally:
        for p in patches:
            p.stop()
