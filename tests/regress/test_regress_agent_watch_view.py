# tests/regress/test_regress_agent_watch_view.py
"""回归: `/agent watch <id>` 子代理视角 (2026-10-28).

## 要什么

用户原话: "能'切换'到子代理视角，实时看子代理怎么干活；之前那个设计太不好了。"

设计取舍（守住这三条，别又做复杂了）：

1. **不接管屏幕** —— 不 alternate screen、不改渲染器，就是往下追加打印；
   Ctrl-C 退出，REPL 照常可用。
2. **单一数据源** —— 子代理的 `messages` 表。主代理 `read_agent_history` 读它，
   用户切视角也读它，不存在两套版本。
3. **只读** —— 不发消息、不打断。要操控走主代理的 followup_task / interrupt_agent。

## 守卫点

1. `_looks_like_session_id`：12 位 hex / `ex_` 外壳 / 长会话名 → True；子命令 → False
2. `_render_message`：assistant 原始响应 JSON 不许上屏（只出正文 + 工具名）
3. `_render_message`：tool 行用 ✓/✗ 标成败（落库键是 `success` 不是 `tool_success`）
4. `render_subagent_list`：在跑的标 ★，带 id 方便 watch；空时给下一步提示
5. `watch_subagent`：终态自动停、只打印增量、不重复打印
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

import core.memory.conversation_ledger as cl
from cli import subagent_view as sv
from cli.agent_peek import looks_like_session_id as _looks_like_session_id


@pytest.fixture(autouse=True)
def _empty_ledger_root(monkeypatch, tmp_path):
    """C8 迁移（未删用例）：`watch_subagent` / `print_transcript_once` 翻成
    JSONL-first 后，起跑先查账本（`count_session_entries_any_user`）。本文件
    全部用例测的都是 **SQLite 兜底路径**（patch 掉 `StandardSessionDB`），必须把
    账本 root 指到不存在的 tmp 子目录 → 账本恒空 → `count=0` → 落 SQLite。
    不 patch 会读到生产 `~/.xiaolei/history`（里面有 55d8a83d4262 等真实条目）→ 不 hermetic。
    """
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "no_ledger")


# ── ① id 识别 ───────────────────────────────────────────────

@pytest.mark.parametrize("token", [
    "55d8a83d4262",
    "ex_9f2b1c",
    "2026-10-28_101708_子代理模式_general_用_task_工具派一个_ge",
])
def test_session_id_recognized(token):
    assert _looks_like_session_id(token) is True


@pytest.mark.parametrize("token", ["", "list", "watch", "ls", "call", "explore", "abc123"])
def test_subcommands_not_treated_as_id(token):
    assert _looks_like_session_id(token) is False


# ── ② 渲染：原始 JSON 不上屏 ─────────────────────────────────

def test_assistant_raw_json_rendered_as_text_only():
    raw = json.dumps({"choices": [{"message": {"role": "assistant", "content": "好", "tool_calls": []}}]})
    out = sv._render_message({"role": "assistant", "content": raw, "created_at": "2026-10-28T10:17:55"}, 3)
    assert "choices" not in out and "usage" not in out
    assert out.endswith("好")


def test_assistant_tool_call_line_shows_tool_names():
    raw = json.dumps({"choices": [{"message": {
        "content": "",
        "tool_calls": [{"function": {"name": "write_file", "arguments": "{}"}}],
    }}]})
    out = sv._render_message({"role": "assistant", "content": raw}, 3)
    assert "write_file" in out
    assert "{" not in out


def test_assistant_plain_text_passes_through():
    out = sv._render_message({"role": "assistant", "content": "任务完成"}, 5)
    assert out.endswith("任务完成")


# ── ③ 工具行成败标记 ────────────────────────────────────────

def test_tool_row_success_mark():
    out = sv._render_message({
        "role": "tool", "content": "[write_file] OK",
        "tool_data": {"tool_name": "write_file", "success": True},
    }, 4)
    assert "✓" in out and "write_file" in out


def test_tool_row_failure_mark():
    out = sv._render_message({
        "role": "tool", "content": "[write_file] 失败",
        "tool_data": {"tool_name": "write_file", "success": False},
    }, 4)
    assert "✗" in out


def test_tool_row_legacy_key_still_works():
    out = sv._render_message({
        "role": "tool", "content": "[x] OK",
        "tool_data": {"tool_name": "x", "tool_success": True},
    }, 4)
    assert "✓" in out


# ── ④ 列表 ──────────────────────────────────────────────────

def test_list_renders_live_agents(monkeypatch):
    monkeypatch.setattr(sv, "list_subagent_sessions", lambda limit=20: [{
        "session_id": "55d8a83d4262", "profile": "general", "state": "running",
        "task": "写一个文件", "live": True,
    }])
    out = sv.render_subagent_list()
    assert "55d8a83d4262" in out
    assert "★" in out
    assert "/agent watch" in out


def test_list_empty_gives_next_step(monkeypatch):
    monkeypatch.setattr(sv, "list_subagent_sessions", lambda limit=20: [])
    out = sv.render_subagent_list()
    assert "/task" in out


# ── ⑤ 跟随 ──────────────────────────────────────────────────

class _FakeDB:
    """最小假库：get_messages 返回预置行，count_messages 给总数。"""

    def __init__(self, rows):
        self._rows = rows

    def get_messages(self, sid, *, limit=50, offset=0):
        return self._rows[offset:offset + limit]

    def count_messages(self, sid):
        return len(self._rows)


def _patch_db(monkeypatch, rows):
    from core.memory import session_db_standard as sdb
    monkeypatch.setattr(sdb, "StandardSessionDB", lambda *a, **k: _FakeDB(rows))
    monkeypatch.setattr(sv, "_session_meta", lambda sid: {"task": "写一个文件", "profile": "general"})
    monkeypatch.setattr(sv, "_subagent_state", lambda sid: "completed")


def test_watch_prints_increment_and_stops_on_terminal(monkeypatch, capsys):
    rows = [
        {"seq": 1, "role": "user", "content": "You are a general-purpose developer agent.", "tool_data": None},
        {"seq": 2, "role": "assistant", "content": "好", "tool_data": None},
    ]
    _patch_db(monkeypatch, rows)
    printed = asyncio.run(sv.watch_subagent("55d8a83d4262", poll=0.01))
    out = capsys.readouterr().out
    assert printed == 1, "第 1 条是 persona, 不该算进正文条数"
    assert "好" in out
    assert "general-purpose developer agent" not in out, "persona 几千字不该刷屏"
    assert "已结束" in out


def test_watch_empty_transcript_says_so(monkeypatch, capsys):
    _patch_db(monkeypatch, [])
    printed = asyncio.run(sv.watch_subagent("55d8a83d4262", poll=0.01))
    out = capsys.readouterr().out
    assert printed == 0
    assert "没有流水记录" in out


def test_watch_does_not_reprint_seen_messages(monkeypatch, capsys):
    """增量：同一个 seq 只打一次。"""
    rows = [
        {"seq": 1, "role": "user", "content": "persona", "tool_data": None},
        {"seq": 2, "role": "assistant", "content": "第一步", "tool_data": None},
        {"seq": 3, "role": "assistant", "content": "第二步", "tool_data": None},
    ]
    _patch_db(monkeypatch, rows)
    asyncio.run(sv.watch_subagent("55d8a83d4262", poll=0.01))
    out = capsys.readouterr().out
    assert out.count("第一步") == 1
    assert out.count("第二步") == 1


def test_print_transcript_once_skips_persona(monkeypatch, capsys):
    rows = [
        {"seq": 1, "role": "user", "content": "persona blob", "tool_data": None},
        {"seq": 2, "role": "assistant", "content": "结论", "tool_data": None},
    ]
    _patch_db(monkeypatch, rows)
    n = sv.print_transcript_once("55d8a83d4262")
    out = capsys.readouterr().out
    assert n == 2
    assert "persona blob" not in out
    assert "结论" in out


# ── ⑥ 命令解析：/agent 后面整串都在 action 里 ─────────────────

def _parsed(text):
    from cli.command_parser import CommandParser
    return CommandParser().parse(text)


def test_agent_watch_dispatches_with_real_parser(monkeypatch):
    """`/agent watch <id>`：解析器把整串塞进 action，必须切出子命令 + 参数。"""
    import cli.handlers.task_handler as th

    seen = []

    async def _fake_watch(session_id):
        seen.append(session_id)

    handler = SimpleNamespace(_watch_subagent=_fake_watch)
    asyncio.run(th.TaskHandler.handle_agent(handler, _parsed("/agent watch 55d8a83d4262")))
    assert seen == ["55d8a83d4262"]


def test_agent_bare_id_dispatches_to_static_snapshot(monkeypatch):
    """裸 `/agent <id>` → **静态快照**（2026-10-28 用户拍板修订，原为 watch）。

    迁移说明（守卫随语义迁移，不是删除）：原先此处断言"裸 id → watch"。用户真机
    对比后拍板统一渲染器 —— 裸 id / `/agent` / `/agent 1` 全走 `agent_peek`
    静态快照，实时跟随改为**显式** `/agent watch <id>`（见上一例）。
    """
    import cli.agent_peek as ap
    import cli.handlers.task_handler as th

    seen = []

    async def _fake_show(sid, detail="flow", limit=40):  # noqa: ARG001
        seen.append(sid)

    async def _no_watch(session_id):  # noqa: ARG001
        raise AssertionError("裸 id 不应再进 watch")

    monkeypatch.setattr(ap, "show_agent", _fake_show)

    async def _fake_peek_or_focus(sid, detail="flow", limit=40):  # noqa: ARG001
        await _fake_show(sid, detail=detail, limit=limit)

    handler = SimpleNamespace(_watch_subagent=_no_watch, _peek_or_focus=_fake_peek_or_focus)
    asyncio.run(th.TaskHandler.handle_agent(handler, _parsed("/agent 55d8a83d4262")))
    assert seen == ["55d8a83d4262"]


def test_agent_view_alias_still_static(monkeypatch):
    """`/agent view <id>` 兼容别名保留（同一静态渲染器）。"""
    import cli.agent_peek as ap
    import cli.handlers.task_handler as th

    seen = []

    async def _fake_show(sid, detail="flow", limit=40):  # noqa: ARG001
        seen.append(sid)

    monkeypatch.setattr(ap, "show_agent", _fake_show)

    async def _fake_peek_or_focus(sid, detail="flow", limit=40):  # noqa: ARG001
        await _fake_show(sid, detail=detail, limit=limit)

    handler = SimpleNamespace(_watch_subagent=None, _peek_or_focus=_fake_peek_or_focus)
    asyncio.run(th.TaskHandler.handle_agent(handler, _parsed("/agent view 55d8a83d4262")))
    assert seen == ["55d8a83d4262"]


def test_agent_call_with_args_no_longer_falls_to_help(monkeypatch):
    """`/agent call explore <任务>` 以前 action 是整串 → 掉到帮助页（顺带修掉）。"""
    import cli.agent_tools as at
    import cli.handlers.task_handler as th

    seen = []

    async def _fake_call(agent_type, task):
        seen.append((agent_type, task))

    monkeypatch.setattr(at.AgentTools, "call_agent", staticmethod(_fake_call))
    handler = SimpleNamespace(_watch_subagent=None)
    asyncio.run(th.TaskHandler.handle_agent(
        handler, _parsed("/agent call explore 分析这个目录")))
    assert seen == [("explore", "分析这个目录")]


def test_agent_ls_prints_list(monkeypatch, capsys):
    import cli.handlers.task_handler as th

    monkeypatch.setattr(sv, "list_subagent_sessions", lambda limit=20: [{
        "session_id": "55d8a83d4262", "profile": "general", "state": "running",
        "task": "写文件", "live": True,
    }])
    handler = SimpleNamespace(_watch_subagent=None)
    asyncio.run(th.TaskHandler.handle_agent(handler, _parsed("/agent ls")))
    out = capsys.readouterr().out
    assert "55d8a83d4262" in out


# ── ⑦ Ctrl-C 只退视角，不关 CLI ─────────────────────────────
#
# 为什么单测这个：asyncio 里 Ctrl-C 是在 loop 的 select() 处抛的，协程的
# `except KeyboardInterrupt` 根本收不到 —— 整条 run_until_complete 撤掉，最后
# 落到 REPL 的 `except KeyboardInterrupt` → `cli.running = False`（打"再见"退出
# 程序）。watch 必须自己接管 SIGINT，退出时再还原。

class _SignalSpy:
    """记录 `signal.signal` 的调用（不真的改进程 handler）。

    坑：`asyncio.run()` 的 Runner 自己也会 `signal.signal(SIGINT, ...)`（它收到
    Ctrl-C 会 cancel 主任务）。所以 `installed[0]` 是 **Runner 的** handler，
    触发它等于把主任务 cancel 掉 —— 要拿最后一个（watch 装的）。
    """

    def __init__(self, monkeypatch):
        import signal as _signal
        self.signal = _signal
        self.real = _signal.getsignal
        self.calls = []
        monkeypatch.setattr(_signal, "signal", self._fake)

    def _fake(self, sig, handler):
        self.calls.append((sig, handler))
        return self.real(sig)

    @property
    def installed(self):
        return [c for c in self.calls if callable(c[1])]

    @property
    def ours(self):
        """watch 自己装的那个（最后一个）。"""
        return self.installed[-1][1]

    @property
    def last(self):
        return self.calls[-1]


def test_watch_restores_sigint_after_terminal(monkeypatch, capsys):
    """终态正常退出：装过的 handler 必须还原成原来的（REPL 的 Ctrl-C 照旧）。"""
    _patch_db(monkeypatch, [{"seq": 2, "role": "assistant", "content": "好", "tool_data": None}])
    spy = _SignalSpy(monkeypatch)
    before = spy.real(spy.signal.SIGINT)

    asyncio.run(sv.watch_subagent("55d8a83d4262", poll=0.01))

    assert spy.installed, "watch 期间必须接管 SIGINT"
    assert spy.installed[-1][0] == spy.signal.SIGINT
    assert spy.last == (spy.signal.SIGINT, before), "退出后必须还原旧 handler"


def test_watch_ctrl_c_exits_view_not_cli(monkeypatch, capsys):
    """Ctrl-C → 只退出视角（子代理还在跑），不能一路抛到 REPL 把 CLI 关掉。"""
    _patch_db(monkeypatch, [{"seq": 2, "role": "assistant", "content": "干活中", "tool_data": None}])
    monkeypatch.setattr(sv, "_subagent_state", lambda sid: "running")  # 永远不会自己停
    spy = _SignalSpy(monkeypatch)

    async def _run():
        task = asyncio.create_task(
            sv.watch_subagent("55d8a83d4262", poll=0.01, max_idle=600))
        await asyncio.sleep(0.05)
        spy.ours(spy.signal.SIGINT, None)  # 等价于用户按 Ctrl-C
        return await asyncio.wait_for(task, timeout=5)

    printed = asyncio.run(_run())
    out = capsys.readouterr().out
    assert printed == 1
    assert "已退出子代理视角" in out
    assert "再见" not in out
    assert "还在跑" in out, "要告诉用户子代理没死，能再回来"


def test_watch_ctrl_c_still_restores_handler(monkeypatch, capsys):
    """Ctrl-C 退出这条路径也必须还原 SIGINT（否则之后 Ctrl-C 直接杀进程）。"""
    _patch_db(monkeypatch, [{"seq": 2, "role": "assistant", "content": "x", "tool_data": None}])
    monkeypatch.setattr(sv, "_subagent_state", lambda sid: "running")
    spy = _SignalSpy(monkeypatch)
    before = spy.real(spy.signal.SIGINT)

    async def _run():
        task = asyncio.create_task(sv.watch_subagent("55d8a83d4262", poll=0.01, max_idle=600))
        await asyncio.sleep(0.05)
        spy.ours(spy.signal.SIGINT, None)
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(_run())
    assert spy.last == (spy.signal.SIGINT, before)


# ── ⑧ /agent log：回看完整流水（不截断） ─────────────────────

def test_print_transcript_full_keeps_long_tool_output(monkeypatch, capsys):
    """watch 会截断（滚动跟随要防刷屏），log 不截断 —— 长工具输出要看全。"""
    long_out = "X" * 800
    rows = [
        {"seq": 1, "role": "user", "content": "persona blob", "tool_data": None},
        {"seq": 2, "role": "tool", "content": long_out,
         "tool_data": {"tool_name": "execute_shell", "success": True}},
    ]
    _patch_db(monkeypatch, rows)
    sv.print_transcript_once("55d8a83d4262", limit=10, full=True)
    out = capsys.readouterr().out
    assert long_out in out, "log 必须打全文"


def test_print_transcript_default_is_full(monkeypatch, capsys):
    long_out = "Y" * 500
    _patch_db(monkeypatch, [{"seq": 2, "role": "tool", "content": long_out,
                             "tool_data": {"tool_name": "read_file", "success": True}}])
    sv.print_transcript_once("55d8a83d4262")
    assert long_out in capsys.readouterr().out


def test_watch_still_truncates(monkeypatch, capsys):
    """反向对照：watch 是滚动跟随，不能把 800 字整段刷上屏。"""
    long_out = "Z" * 800
    _patch_db(monkeypatch, [{"seq": 2, "role": "tool", "content": long_out,
                             "tool_data": {"tool_name": "execute_shell", "success": True}}])
    asyncio.run(sv.watch_subagent("55d8a83d4262", poll=0.01))
    out = capsys.readouterr().out
    assert long_out not in out


def test_agent_log_dispatches_with_real_parser(monkeypatch, capsys):
    """/agent log <id> <N> —— 解析器整串塞 action，要切出 id + 条数。"""
    import cli.handlers.task_handler as th

    seen = []
    monkeypatch.setattr(sv, "print_transcript_once",
                        lambda sid, limit=60, full=True: seen.append((sid, limit, full)))

    handler = th.TaskHandler(None)  # _log_subagent 不碰 cli
    asyncio.run(handler.handle_agent(_parsed("/agent log 55d8a83d4262 20")))
    assert seen == [("55d8a83d4262", 20, True)]


def test_agent_log_default_limit_and_bad_count(monkeypatch, capsys):
    import cli.handlers.task_handler as th

    seen = []
    monkeypatch.setattr(sv, "print_transcript_once",
                        lambda sid, limit=60, full=True: seen.append((sid, limit)))

    handler = th.TaskHandler(None)
    asyncio.run(handler.handle_agent(_parsed("/agent log 55d8a83d4262")))
    asyncio.run(handler.handle_agent(_parsed("/agent log 55d8a83d4262 abc")))
    assert seen == [("55d8a83d4262", 60), ("55d8a83d4262", 60)]
    assert "看不懂" in capsys.readouterr().out


def test_agent_log_requires_id(capsys):
    import cli.handlers.task_handler as th

    handler = th.TaskHandler(None)
    asyncio.run(handler.handle_agent(_parsed("/agent log")))
    out = capsys.readouterr().out
    assert "用法" in out


# ── ⑦ 抬头 profile 缺失 → 退回内存 session（真机 `▸ 子代理 ?`）────

def _fake_manager(profile="general", task="写一个文件"):
    sess = SimpleNamespace(
        profile=SimpleNamespace(value=profile),
        task_description=task,
        metadata={},
    )
    return SimpleNamespace(get=lambda sid: sess)


def test_session_meta_falls_back_to_memory_for_missing_profile(monkeypatch):
    """真机 `/agent a6398dd8`：库 meta 只有 task、没有 profile → 抬头打成 `?`。

    库里 task 仍然优先（原始任务更准），只补库缺的 profile。
    """
    from core.memory import session_db_standard as sdb
    from core.multi_agent_v2.agents.subagent import spawn as sp

    class _DB:
        def get_session_row(self, sid):  # noqa: ARG002
            return {"meta_json": '{"task": "任务原文"}'}

    monkeypatch.setattr(sdb, "StandardSessionDB", lambda *a, **k: _DB())
    monkeypatch.setattr(sp, "get_session_manager", lambda: _fake_manager())

    meta = sv._session_meta("a6398dd8")
    assert meta["profile"] == "general"
    assert meta["task"] == "任务原文", "库里的 task 优先, 不被内存覆盖"


def test_session_meta_returns_db_when_complete(monkeypatch):
    """库 meta 齐了就不碰内存（避免多加一层不确定来源）。"""
    from core.memory import session_db_standard as sdb
    from core.multi_agent_v2.agents.subagent import spawn as sp

    class _DB:
        def get_session_row(self, sid):  # noqa: ARG002
            return {"meta_json": '{"task": "库任务", "profile": "analyze"}'}

    def _boom():
        raise AssertionError("meta 完整时不该碰内存")

    monkeypatch.setattr(sdb, "StandardSessionDB", lambda *a, **k: _DB())
    monkeypatch.setattr(sp, "get_session_manager", _boom)
    assert sv._session_meta("sid") == {"task": "库任务", "profile": "analyze"}


def test_watch_header_shows_profile_from_memory(monkeypatch, capsys):
    """库 meta 为空 → 抬头不许再是 `▸ 子代理 ?`，要显示 general。"""
    from core.memory import session_db_standard as sdb
    from core.multi_agent_v2.agents.subagent import spawn as sp

    rows = [
        {"seq": 1, "role": "user", "content": "persona", "tool_data": None},
        {"seq": 2, "role": "assistant", "content": "结论", "tool_data": None},
    ]

    class _DB:
        def get_session_row(self, sid):  # noqa: ARG002
            return {"meta_json": "{}"}

        def get_messages(self, sid, *, limit=50, offset=0):  # noqa: ARG002
            return rows[offset:offset + limit]

        def count_messages(self, sid):  # noqa: ARG002
            return len(rows)

    monkeypatch.setattr(sdb, "StandardSessionDB", lambda *a, **k: _DB())
    monkeypatch.setattr(sp, "get_session_manager", lambda: _fake_manager())
    monkeypatch.setattr(sv, "_subagent_state", lambda sid: "completed")
    sv.print_transcript_once("a6398dd8")
    out = capsys.readouterr().out
    assert "▸ 子代理 general · a6398dd8" in out
    assert "▸ 子代理 ?" not in out
