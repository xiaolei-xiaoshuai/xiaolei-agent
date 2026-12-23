"""回归: `/agent <id>` 流内查看器（2026-10-28 方案 A 第 3 步）。

根因: 默认不该把子代理原文糊在主输出里（那是它自己的话，不是主代理结论），
但"想看细节"没有低成本入口 —— 只有 read_agent_history 工具（主代理侧）或翻日志。
全屏覆盖层方向已否（alt-screen + fd 静音 + 键读线程）。正确形态：流内一段块，
打完就回 REPL，不接管屏幕。

守卫:
  1. 识别与派发: session id 形状判定（list/call/analyze 不误判）; `/agent` 动作
     拆分修复（自然语言解析后 action 是整句，旧实现整句比对导致 call/analyze 失效）。
  2. 渲染: `<agent_history>` 信封 → 块头 / 断点 / [N] 步骤 / 尾注; 运行中加提示。
  3. 不接管屏幕: 源码零 alt-screen / dup2 / termios / 键读线程。
  4. StreamView.print_block: 活动线先落定、块从行头开始、打完活动线回到底部。
"""
import asyncio
from pathlib import Path

import pytest

import cli.agent_peek as ap
import core.memory.session_db_standard as sdb_mod


@pytest.fixture()
def db(monkeypatch, tmp_path):
    """临时 SQLite（与 test_regress_read_agent_history 同口径）。

    C8 迁移（未删用例）：read_agent_lines 已翻 JSONL-first。账本 root 指到
    不存在的 tmp 子目录 → 账本恒空 → SQLite 路径断言照旧生效（hermetic）。"""
    import core.memory.conversation_ledger as cl
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "no_ledger")
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "peek.db"))
    return sdb_mod.StandardSessionDB()


@pytest.fixture()
def _no_ledger(monkeypatch, tmp_path):
    """C8 迁移：单独给不用 db fixture 的读口用例兜账本（账本恒空 → 落 SQLite）。"""
    import core.memory.conversation_ledger as cl
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "no_ledger")


class _FakeSess:
    def __init__(self, state="completed", phase="done", partial=None):
        self.state = state
        self.phase = phase
        self.metadata = {"partial": partial} if partial else {}


class _FakeMgr:
    def __init__(self, sessions=None):
        self._sessions = sessions or {}

    def get(self, sid):
        return self._sessions.get(sid)


def _patch_mgr(monkeypatch, sessions=None):
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeMgr(sessions))


def test_session_id_shape():
    # 与另一条线（subagent_view 守卫）统一口径: 6 位纯 hex 太像短代号，不当 id
    assert ap.looks_like_session_id("c9dc6dda4496")
    assert ap.looks_like_session_id("ex_9f2b1c")                       # 外壳前缀
    assert ap.looks_like_session_id("2026-10-28_x_子代理_general_y")    # 描述性会话名
    assert not ap.looks_like_session_id("abcdef")     # 6 位纯 hex → 子命令
    assert not ap.looks_like_session_id("list")
    assert not ap.looks_like_session_id("call")
    assert not ap.looks_like_session_id("analyze")
    assert not ap.looks_like_session_id("abcdefg")   # g 非 hex
    assert not ap.looks_like_session_id("12345")     # 太短


def test_agent_action_split_fixes_nl_parse():
    """自然语言解析把整句塞进 action —— 首词拆分必须恢复 list/call/analyze。"""
    from cli.command_parser import parse_command
    from cli.handlers.task_handler import _split_agent_action

    def _split(text):
        p = parse_command(text)
        return _split_agent_action(p.action, p.remaining)

    assert _split("/agent list") == ("list", "")
    assert _split("/agent analyze 审查代码") == ("analyze", "审查代码")
    assert _split("/agent call Expert 分析问题") == ("call", "Expert 分析问题")
    assert _split("/agent c9dc6dda4496 --full") == ("c9dc6dda4496", "--full")
    assert _split("/agent view c9dc6dda4496") == ("view", "c9dc6dda4496")


def test_read_lines_renders_block_without_envelope(db, monkeypatch):
    sid = "deadbeef01"
    db.record_message(sid, "user", "分析 src 的模块依赖")
    db.record_message(sid, "assistant", "依赖集中在 core/")
    db.upsert(sid, "completed", parent_id="p1")
    _patch_mgr(monkeypatch, {sid: _FakeSess(state="completed", phase="done")})

    lines = asyncio.run(ap.read_agent_lines(sid))
    text = "\n".join(lines)
    assert lines[0].startswith("── agent deadbeef"), lines[0]
    assert "completed" in lines[0] and "done" in lines[0]
    assert "[1] user: 分析 src 的模块依赖" in text
    assert "[2] assistant: 依赖集中在 core/" in text
    assert "<agent_history" not in text and "</agent_history>" not in text
    assert "共 2 条" in text and "显示最近 2 条" in text


def test_running_agent_shows_progress_hint(db, monkeypatch):
    sid = "runningabc"
    db.record_message(sid, "user", "任务进行中")
    db.upsert(sid, "running")
    _patch_mgr(monkeypatch, {sid: _FakeSess(state="running", phase="acting")})

    lines = asyncio.run(ap.read_agent_lines(sid))
    assert "running" in lines[0]
    assert lines[-1].startswith("（仍在运行，以上为当前进度）")


def test_partial_line_rendered_as_breakpoint(db, monkeypatch):
    sid = "partialabc"
    db.record_message(sid, "user", "写到一半")
    db.upsert(sid, "idle_timeout")
    _patch_mgr(monkeypatch, {sid: _FakeSess(
        state="idle_timeout", phase="acting",
        partial={"rounds_done": 3, "phase": "acting", "error": "idle"},
    )})

    text = "\n".join(asyncio.run(ap.read_agent_lines(sid)))
    assert "断点: rounds_done=3" in text, "partial 要变成人话断点行"


def test_llm_envelope_translated_before_truncation(db, monkeypatch):
    """现场真数据: 部分 assistant 行落库的是 `{"choices":…}` 原始信封。

    必须在截断**之前**解析 —— 截一半的 JSON 解析失败，只能原样糊屏。
    """
    import json
    sid = "envelope01"
    db.record_message(sid, "user", "看看 a")
    db.record_message(sid, "assistant", json.dumps({"choices": [{"message": {
        "content": "", "tool_calls": [
            {"function": {"name": "read_file",
                          "arguments": json.dumps({"path": "core/app.py"})}},
            {"function": {"name": "search_files",
                          "arguments": json.dumps({"pattern": "路由"})}},
        ]}}]}))
    db.upsert(sid, "completed")
    _patch_mgr(monkeypatch, {sid: _FakeSess(state="completed", phase="exploring")})

    text = "\n".join(asyncio.run(ap.read_agent_lines(sid)))
    assert "调用 read_file(core/app.py), search_files(路由)" in text, text
    assert '"choices"' not in text and "tool_calls" not in text


def test_envelope_with_text_keeps_conclusion(db, monkeypatch):
    import json
    sid = "envelope02"
    db.record_message(sid, "assistant", json.dumps({"choices": [{"message": {
        "content": "依赖集中在 core/", "tool_calls": []}}]}))
    db.upsert(sid, "completed")
    _patch_mgr(monkeypatch, {sid: _FakeSess(state="completed", phase="done")})

    text = "\n".join(asyncio.run(ap.read_agent_lines(sid)))
    assert "[1] assistant: 依赖集中在 core/" in text, text


def test_recent_list_and_numeric_index(db, monkeypatch):
    """最省事的入口: `/agent` → 最近一个；`/agent list` → 编号；`/agent 1` → 第 1 个。"""
    db.upsert("aaaaaaaaaa", "completed", parent_id="p1",
              updated_at="2026-10-27T10:00:00", meta={"task": "任务A", "phase": "done"})
    db.record_message("aaaaaaaaaa", "user", "a")
    db.upsert("bbbbbbbbbb", "error", parent_id="p1",
              updated_at="2026-10-27T12:00:00", meta={"task": "任务B", "phase": "blocked"})

    rows = ap.recent_agents()
    assert [r["session_id"] for r in rows] == ["bbbbbbbbbb", "aaaaaaaaaa"], "新→旧"
    assert rows[0]["status"] == "error" and rows[0]["phase"] == "blocked"
    assert ap.resolve_recent("1") == "bbbbbbbbbb"
    assert ap.resolve_recent("2") == "aaaaaaaaaa"
    assert ap.resolve_recent("9") == ""          # 越界 → 调用方退回列表
    assert ap.resolve_recent("list") == ""

    lines = ap.render_recent(rows)
    assert any("1) bbbbbbbb" in x and "error/blocked" in x for x in lines)
    assert any("/agent" in x and "最近一个" in x for x in lines)


def test_bare_agent_opens_latest_and_index_dispatches(monkeypatch):
    import cli.agent_peek as peek
    from cli.command_parser import parse_command
    from cli.handlers.task_handler import TaskHandler

    seen = []

    async def fake_latest(detail="flow", limit=40):
        seen.append(("latest", detail, limit))

    async def fake_agent(sid, detail="flow", limit=40):
        seen.append(("agent", sid, detail, limit))

    async def fake_recent():
        seen.append(("recent",))

    monkeypatch.setattr(peek, "show_latest", fake_latest)
    monkeypatch.setattr(peek, "show_agent", fake_agent)
    monkeypatch.setattr(peek, "show_recent", fake_recent)
    h = TaskHandler(cli=None)

    asyncio.run(h.handle_agent(parse_command("/agent")))
    assert seen == [("latest", "flow", 40)], "裸 /agent 不该再打帮助"

    seen.clear()
    asyncio.run(h.handle_agent(parse_command("/agent --full")))
    assert seen == [("latest", "full", 40)]

    seen.clear()
    asyncio.run(h.handle_agent(parse_command("/agent list")))
    assert seen == [("recent",)]

    seen.clear()
    monkeypatch.setattr(peek, "resolve_recent", lambda i: "abc123")
    asyncio.run(h.handle_agent(parse_command("/agent 1 --full --limit 9")))
    assert seen == [("agent", "abc123", "full", 9)]

    seen.clear()
    monkeypatch.setattr(peek, "resolve_recent", lambda i: "")
    asyncio.run(h.handle_agent(parse_command("/agent 7")))
    assert seen == [("recent",)], "序号越界退回列表，不报错"


def test_valueless_flag_not_swallowed_by_next_flag():
    """`--full --limit 9` 老解析会把 `--full` 的值吃成 `--limit`，然后丢 9。

    现场: `/agent 1 --full --limit 9` → action="1 9", params={}。
    修法: 值的形状不能以 `-` 开头（`(?!-)`）。
    """
    from cli.command_parser import parse_command

    p = parse_command("/agent 1 --full --limit 9")
    assert p.params.get("limit") == "9", p.params
    assert "--full" in p.action, p.action

    p2 = parse_command("/run --verbose --limit 5")
    assert p2.params == {"limit": "5"}, p2.params
    assert p2.action == "--verbose", p2.action


def test_unknown_session_becomes_warning_not_raise(monkeypatch, tmp_path, _no_ledger):
    # C8 迁移：SQLite 也指 tmp（原用例读生产库是只读的，顺势封闭 hermetic）
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "peek_unknown.db"))
    _patch_mgr(monkeypatch)
    lines = asyncio.run(ap.read_agent_lines("nosuch123456"))
    assert len(lines) == 1 and lines[0].startswith("⚠️")


def test_viewer_never_takes_over_screen():
    """源码红线: 不 alt-screen / 不 dup fd / 不改 termios / 不读键。"""
    src = (Path(__file__).resolve().parents[2] / "cli" / "agent_peek.py").read_text(
        encoding="utf-8")
    for bad in ("1049h", "dup2", "termios", "setcbreak", "setraw"):
        assert bad not in src, f"查看器不得使用覆盖层手段: {bad}"


def test_stream_view_print_block_settles_live_row_first():
    """print_block: 活动线先落定 → 块从行头开始 → 活动线回到底部继续刷新。"""
    import io
    from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind
    from cli.stream_view import StreamView

    class Bus:
        def subscribe(self, cb): pass
        def unsubscribe(self, cb): pass
        def agents(self, running_only=False): return []

    def mk(kind, sid, label="", task="", **data):
        import time
        return AgentEvent(kind=EventKind(kind), agent_sid=sid, agent_label=label,
                          agent_task=task, ts=time.time(), data=data)

    buf = io.StringIO()
    view = StreamView(out=buf, bus=Bus(), now=lambda: 1700000000.0)

    async def _run():
        async with view as v:
            v._on_bus_event(mk("tool_start", "main"))
            v._on_bus_event(mk("state", "sid1", "analyze", "任务A", state="running"))
            v._on_bus_event(mk("tool_start", "sid1", "analyze", "任务A",
                               tool="grep", intent="找路由"))
            assert v._parked
            v.print_block(["── agent abc123 · running · acting ──",
                           "[1] user: 分析 src"])
            out = buf.getvalue()
            assert "\x1b[K──" not in out, "块不得拼在活动线尾巴上"
            block_at = out.index("── agent abc123")
            assert out.rfind("\n", 0, block_at) > 0
            assert v._parked, "打印完活动线必须回到底部 (前台窗口未结束)"

    asyncio.run(_run())
