# tests/regress/test_regress_subagent_m6_m8_persistence.py
"""M6 + M8 — 子代理会话增量持久化 + 消息流式入 SQLite 的回归守卫。

根因:
  M6: SubagentSession 只在 create() 落 pending、收尾才回写 → 进程 crash/kill 后
      ~/.xiaolei/subagent_sessions/*.json 永久停在 pending/running (观测上"永远在跑"),
      且丢失"跑到第几轮/什么 phase"。修复: spawn.py:527 起点落盘 +
      react_core 轮末/idle 检查点 (spawn.persist_subagent_checkpoint) +
      types._reclaim_if_stale 按 TTL 回收非终态残留。
  M8: 子代理整段不写 StandardSessionDB.record_message (react_core 旧代码
      `if not _is_subagent` 才落 tool 行) → 崩溃后只剩 JSON 会话壳, 没有部分上下文。
      修复: react_core._sqlite_log_message (append-only + 永不抛) 接入
      user/assistant/tool 三类消息, session_db_standard.safe_record_message 单一入口。

守卫点 (全部 hermetic: mock LLM/router, 临时目录, 不碰生产 ~/.xiaolei 写路径):
  M6-1 spawn_subagent 起点即有 state=running 的落盘记录
  M6-2 persist_subagent_checkpoint 更新 phase/rounds 并写盘
  M6-3 checkpoint helper 永不抛 (管理器炸/会话缺失 → False)
  M6-4 _load_sessions 回收超龄非终态会话, 不动新鲜会话与终态
  M6-5 react_core 轮末接入 checkpoint (源码接线守卫)
  M8-1 safe_record_message 追加新行 + 返回 True
  M8-2 safe_record_message 永不抛 (DB 异常/空内容 → False)
  M8-3 子代理 run_react → C9 起不再写 SQLite messages, user/assistant/tool
      三类流水全量进 JSONL 账本 (原名 test_subagent_run_streams_messages_into_sqlite)
  M8-4 主代理 run_react → C9 起不再写 SQLite messages, 流水进账本
      (原名 test_main_agent_run_keeps_recording_messages)

C9 迁移注 (2026-11-17, 用例未删, 语义换防): M8 原目的「子代理部分上下文入
SQLite 可恢复」由 JSONL 账本接管 (C1 全量 + C7 工具行 + C8 读口 JSONL-first),
`_sqlite_log_message` 变 no-op 墓碑 (缝形保留, 调用点 require_subagent 门控
照旧)。M8-1/M8-2 的 API 测试保留 (API 未删: 兜底读口 + web 桥仍在用)。
sessions 元数据表 upsert 保留至 C10。
"""
import asyncio
import inspect
import json
import os
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.multi_agent_v2.agents.subagent import types as sub_types
from core.multi_agent_v2.agents.subagent.types import AgentProfile, SubagentSession


def _run(coro):
    return asyncio.run(coro)


# ═════════════════════════════════════════════════════════════════
# M6-1: 起点检查点 — running 必须在收尾前落盘
# ═════════════════════════════════════════════════════════════════

class _RecordingSessionManager:
    """内存会话管理器 + 逐次落盘快照 (state 序列可断言)。"""

    def __init__(self):
        self.sessions = {}
        self.saves = []  # (sid, state, phase, start_time)

    def create(self, parent_id="", profile=AgentProfile.GENERAL, task="", **meta):
        s = SubagentSession.create(parent_id, profile, task, **meta)
        self.sessions[s.session_id] = s
        self._save_session(s)
        return s

    def get(self, sid):
        return self.sessions.get(sid)

    def _save_session(self, session):
        self.saves.append((session.session_id, session.state,
                           session.phase, session.start_time))


class _BoomManager:
    def get(self, sid):
        raise RuntimeError("manager exploded")

    def _save_session(self, session):
        raise RuntimeError("save exploded")


def test_spawn_writes_running_checkpoint_before_terminal(monkeypatch):
    mgr = _RecordingSessionManager()
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: mgr)

    async def fake_react(**kw):
        return {"success": True, "answer": "子代理结论", "error": "",
                "iterations": 2, "phase": "acting", "tool_results": []}

    monkeypatch.setattr(react_mod, "run_react", fake_react)
    out = _run(spawn_mod.spawn_subagent("短任务", profile=AgentProfile.GENERAL))

    states = [s for (_sid, s, _p, _t) in mgr.saves]
    assert out["state"] == "completed", out
    assert states.count("running") >= 1, f"起点必须有 running 落盘: {states}"
    assert states.index("running") < states.index("completed"), \
        f"running 检查点必须早于终态落盘: {states}"
    running_saves = [t for (_sid, s, _ph, t) in mgr.saves if s == "running"]
    assert all(t > 0 for t in running_saves), "running 快照必须带 start_time"


# ═════════════════════════════════════════════════════════════════
# M6-2 / M6-3: checkpoint helper
# ═════════════════════════════════════════════════════════════════

def test_checkpoint_helper_persists_phase_and_rounds(tmp_path, monkeypatch):
    storage = tmp_path / "subs"
    storage.mkdir()
    monkeypatch.setattr(sub_types.SubagentSessionManager, "_get_storage_dir",
                        lambda self: str(storage))
    mgr = sub_types.SubagentSessionManager()
    sess = mgr.create("parent-1", AgentProfile.BUILD, "构建任务")
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: mgr)

    ok = spawn_mod.persist_subagent_checkpoint(
        sess.session_id, phase="acting", rounds_done=3,
        exit_reason="tool_round", state="running")

    assert ok is True
    on_disk = json.loads((storage / f"{sess.session_id}.json").read_text(encoding="utf-8"))
    assert on_disk["phase"] == "acting"
    assert on_disk["state"] == "running"
    assert on_disk["metadata"]["rounds_done"] == 3
    assert on_disk["metadata"]["last_exit_reason"] == "tool_round"


def test_checkpoint_helper_never_raises(monkeypatch):
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _BoomManager())
    assert spawn_mod.persist_subagent_checkpoint("any", phase="acting") is False
    assert spawn_mod.persist_subagent_checkpoint("") is False

    class _Empty:
        def get(self, sid):
            return None
        def _save_session(self, session):
            raise AssertionError("会话缺失时不应落盘")

    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _Empty())
    assert spawn_mod.persist_subagent_checkpoint("missing") is False


# ═════════════════════════════════════════════════════════════════
# M6-4: 崩溃残留回收
# ═════════════════════════════════════════════════════════════════

def _write_session(storage, session):
    mgr = sub_types.SubagentSessionManager()
    mgr._storage_dir = str(storage)
    mgr._save_session(session)
    return mgr


def test_stale_running_session_reclaimed_on_load(tmp_path, monkeypatch):
    storage = tmp_path / "subs"
    storage.mkdir()
    monkeypatch.setattr(sub_types.SubagentSessionManager, "_get_storage_dir",
                        lambda self: str(storage))

    stale = SubagentSession.create("p", AgentProfile.GENERAL, "崩溃任务")
    stale.state, stale.start_time = "running", time.time() - 7200
    fresh = SubagentSession.create("p", AgentProfile.GENERAL, "新任务")
    fresh.state, fresh.start_time = "running", time.time()
    dead = SubagentSession.create("p", AgentProfile.GENERAL, "已失败任务")
    dead.state, dead.start_time, dead.error = "error", time.time() - 7200, "boom"
    for s in (stale, fresh, dead):
        _write_session(storage, s)

    restored = sub_types.SubagentSessionManager()
    restored._load_sessions()

    got_stale = restored.get(stale.session_id)
    assert got_stale.state == "interrupted", "超龄 running 必须回收, 不能永久在跑"
    assert got_stale.metadata.get("recovered_after_crash") is True
    assert got_stale.end_time > 0
    on_disk = json.loads((storage / f"{stale.session_id}.json").read_text(encoding="utf-8"))
    assert on_disk["state"] == "interrupted", "回收结果必须回写 JSON"

    assert restored.get(fresh.session_id).state == "running", "新鲜 running 不得误回收"
    assert restored.get(dead.session_id).state == "error", "终态不得改写"


# ═════════════════════════════════════════════════════════════════
# M6-5: 接线守卫 (源码级)
# ═════════════════════════════════════════════════════════════════

def test_react_round_end_wires_checkpoint():
    src = inspect.getsource(react_mod)
    assert "persist_subagent_checkpoint" in src, "react_core 轮末必须接入 M6 检查点"
    assert "_reclaim_if_stale" in inspect.getsource(sub_types), "加载侧必须有崩溃回收"


# ═════════════════════════════════════════════════════════════════
# M8: safe_record_message
# ═════════════════════════════════════════════════════════════════

def test_safe_record_message_appends_rows(tmp_path):
    from core.memory.session_db_standard import StandardSessionDB, safe_record_message

    db_path = str(tmp_path / "m8.db")
    with patch("core.memory.session_db_standard.SESSION_DB_PATH", db_path):
        assert safe_record_message("s1", "user", "第一条") is True
        assert safe_record_message("s1", "assistant", "第二条") is True

    db = StandardSessionDB(db_path)
    rows = db._conn.execute(
        "SELECT seq, role, content FROM messages WHERE session_id='s1' ORDER BY seq"
    ).fetchall()
    assert [(r[1], r[2]) for r in rows] == [("user", "第一条"), ("assistant", "第二条")], \
        "必须是 append-only 新行, 不得覆盖/改写"
    assert [r[0] for r in rows] == [1, 2], "seq 单调递增"


def test_safe_record_message_never_raises():
    from core.memory import session_db_standard as sdb

    assert sdb.safe_record_message("s", "user", "   ") is False, "空内容不写"
    assert sdb.safe_record_message("", "user", "x") is False, "无会话不写"

    class _BadDB:
        def __init__(self, *a, **k):
            raise OSError("disk full")

    with patch.object(sdb, "StandardSessionDB", _BadDB):
        assert sdb.safe_record_message("s", "user", "x") is False, "DB 炸必须降级不抛"


# ═════════════════════════════════════════════════════════════════
# M8-3 / M8-4: run_react 端到端 (mock LLM)
# ═════════════════════════════════════════════════════════════════

class _FakeMessageDB:
    """替身 StandardSessionDB — 只记录调用, 不落盘。"""

    calls = []

    def __init__(self, *a, **k):
        pass

    def upsert(self, sid, *a, **k):
        _FakeMessageDB.calls.append(("upsert", sid))

    def record_message(self, sid, role, content, tool_data=None, **k):
        _FakeMessageDB.calls.append(("record_message", sid, role, str(content), tool_data))
        return len(_FakeMessageDB.calls)


def _make_router(replies):
    from core.engine.llm_backend import LLMResponse, _StreamReply

    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    it = iter(replies)

    async def _chat_stream(messages, **kwargs):
        return LLMResponse(content=next(it, "done"), tool_calls=None)

    router.chat_structured_stream = AsyncMock(side_effect=_chat_stream)
    router.chat = AsyncMock(side_effect=lambda msgs, **kw: next(it, "done"))

    async def _stream_compat(messages, **kwargs):
        reply = _StreamReply(next(it, "done"))
        reply.truncated = False
        return reply

    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    router.chat_structured = AsyncMock(
        side_effect=lambda m, **kw: LLMResponse(content=next(it, "done"), truncated=False))
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")
    return router


def _make_reg():
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, ToolDefinition

    reg = ToolRegistry()
    for name, props in (
        ("read_file", {"path": {"type": "string"}}),
        ("write_file", {"path": {"type": "string"}, "content": {"type": "string"}}),
    ):
        m = ToolDefinition(
            name=name, tool_name=name, server="__builtin__",
            description=f"Tool {name}",
            parameters={"type": "object", "properties": props, "required": [list(props)[0]]},
            handler=AsyncMock(return_value={"ok": True, "data": "x"}),
        )
        reg._tools[name] = m
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))
    return reg


@pytest.fixture()
def m8_env(monkeypatch, tmp_path):
    reg = _make_reg()
    p1 = patch("core.engine.llm_backend.get_llm_router")
    p2 = patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry", return_value=reg)
    p3 = patch("core.multi_agent_v2.agents.react_core.ReActCoreMiddleware.on_start", new=AsyncMock())
    p4 = patch("core.memory.session_db_standard.StandardSessionDB", _FakeMessageDB)
    p5 = patch("core.multi_agent_v2.agents.react_core.ReActCoreMiddleware._rag_query",
               new=AsyncMock(return_value=""))
    # C9 迁移: 账本 root 指到 tmp — run_react 的账本写 (user/assistant/tool)
    # 全部落 tmp, 不碰生产 ~/.xiaolei/history。注意必须 patch 成 **Path**:
    # _ledger_dir 是 `HISTORY_ROOT / uid` 的 Path 运算, str 会 TypeError
    # 被 append_entry 的静默兜底吞掉 → 账本写不落地 (实测踩过)。
    p6 = patch("core.memory.conversation_ledger.HISTORY_ROOT", tmp_path / "m8_hist")
    p7 = patch.dict(os.environ, {"XIAOLEI_SPEC_CRITERIA_LLM": "off"})
    for p in (p1, p2, p3, p4, p5, p6, p7):
        p.start()
    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    _lb.get_llm_router.return_value = _make_router(["默认回复"])
    _rc.ReActCoreMiddleware.on_start.side_effect = lambda ctx: setattr(
        ctx, '_tool_cache', list(reg._tools.values())) or None
    _FakeMessageDB.calls = []
    yield _FakeMessageDB
    for p in (p1, p2, p3, p4, p5, p6, p7):
        p.stop()


def _set_replies(replies):
    # 整 router 换新 iter — 引擎走 chat_stream_compat/chat_structured_stream,
    # 只换 .chat 会让其它入口继续吃旧 iter 的 'done' 兜底 (工具调用回复丢失)
    import core.engine.llm_backend as _lb
    _lb.get_llm_router.return_value = _make_router(list(replies))


def _recorded_roles(calls, sid):
    return [c[2] for c in calls if c[0] == "record_message" and c[1] == sid]


@pytest.mark.asyncio
async def test_subagent_run_streams_messages_into_ledger(m8_env):
    """C9 迁移（原 test_subagent_run_streams_messages_into_sqlite，未删）：
    子代理 run_react 的 user/assistant/tool 三类流水全量进 **JSONL 账本**，
    SQLite messages 不再写（墓碑）。"""
    import core.memory.conversation_ledger as cl
    sid = f"m8_sub_{uuid.uuid4().hex[:8]}"
    _set_replies([
        '{"type":"function","function":{"name":"read_file","arguments":{"path":"t.txt"}}}',
        "子代理第一轮读取完成，这里是一段超过二十个字符的中间思考文本。",
        "子代理继续推进任务，第二段同样超过二十个字符的中间思考文本。",
        "任务完成：子代理给出最终结论，这段文本也超过二十个字符。",
    ])
    result = await react_mod.run_react(
        "翻一下 t.txt", max_rounds=3, is_subagent=True, session_id=sid)

    assert result.get("iterations", 0) >= 1
    rows = cl.session_rows_any_user(sid)
    roles = [r["role"] for r in rows]
    assert "user" in roles, f"子代理任务种子必须进账本 user 行: {roles}"
    assert "assistant" in roles, f"子代理思考/结论必须进账本 assistant 行: {roles}"
    assert "tool" in roles, f"子代理工具结果必须进账本 tool 行: {roles}"
    # SQLite 不再写：upsert 之外无 record_message（会话元数据 upsert 保留至 C10）
    bad = [c[0] for c in m8_env.calls if c[0] == "record_message"]
    assert not bad, f"C9 后 run_react 不得写 SQLite messages: {bad}"


@pytest.mark.asyncio
async def test_main_agent_run_keeps_streaming_into_ledger(m8_env):
    """C9 迁移（原 test_main_agent_run_keeps_recording_messages，未删）：
    主代理 run_react 的 user/tool 流水进 **JSONL 账本**（原"仍落 SQLite"口径翻转）。"""
    import core.memory.conversation_ledger as cl
    sid = f"m8_main_{uuid.uuid4().hex[:8]}"
    _set_replies([
        '{"type":"function","function":{"name":"read_file","arguments":{"path":"t.txt"}}}',
        "主代理第一段超过二十个字符的中间思考文本，用于落账验证。",
        "主代理最终结论：任务完成，这段文本同样超过二十个字符。",
    ])
    result = await react_mod.run_react("翻一下 t.txt", max_rounds=3, session_id=sid)

    assert result.get("iterations", 0) >= 1
    rows = cl.session_rows_any_user(sid)
    roles = [r["role"] for r in rows]
    assert "user" in roles, f"主代理 user 行必须进账本: {roles}"
    assert "tool" in roles, f"主代理 tool 行必须进账本: {roles}"
    bad = [c[0] for c in m8_env.calls if c[0] == "record_message"]
    assert not bad, f"C9 后主代理 run_react 不得写 SQLite messages: {bad}"


def test_subagent_tool_branch_writes_ledger_only():
    """C9 迁移（原 test_subagent_tool_branch_writes_sqlite_only，未删）：
    缝形保留 require_subagent 门控（调用点不变），但 M8 写入口已退役——
    缝函数体不再调 safe_record_message（C9 墓碑 no-op）。"""
    src = inspect.getsource(react_mod)
    assert 'require_subagent=True' in src, "调用点缝形必须保留 require_subagent 门控"
    fn = inspect.getsource(react_mod._sqlite_log_message)
    body = fn.split('"""', 2)[2] if '"""' in fn else fn
    assert "safe_record_message" not in body, \
        "C9 墓碑函数体不得再调 safe_record_message 写 SQLite messages"
    assert "C9" in fn, "缝必须标注 C9 墓碑"
