"""守卫: `/agent enter` / `/agent exit` —— 切入子代理会话接着它的上下文继续干.

背景 (2026-10-29 用户拍板):
  OpenCode 底部的「subagent N/M」是可点的 —— 点进去就是那个会话本身, 可以继续
  敲字继续执行, 不是"看流水"。我们此前 `/agent`/ctrl+f 全是只读 (`/agent watch`
  终态就停), 用户要么重派要么自己重读。
  实锤: 子代理 1b31047c 的 72 条流水本来就在 SQLite messages 表里、sessions 表
  也有 parent_id —— 数据面齐了, 缺的只是"接管输入框"这个入口 + 视角标识。

本守卫锁三件事:
  1. `/agent enter <id|序号>` → cli.session_id 变成子会话 id, 历史回灌, 视角标记落位;
  2. `/agent exit` → 回到 parent 会话, 视角标记清空;
  3. TUI 底栏第一行出现 `⛨ sub xxxxxxxx` (有视角时), 无视角时**不出现** (零回归)。
"""
from __future__ import annotations

import asyncio

import pytest

from cli.handlers.task_handler import TaskHandler


class _FakeCli:
    def __init__(self):
        self.session_id = "main0001"
        self.chat_history = []
        self.subagent_focus = None
        self.switched = []

    def switch(self, sid):
        """模拟 SessionHandler.handle_switch 的效果 (含"切换先清视角"语义)。"""
        self.switched.append(sid)
        self.session_id = sid
        self.chat_history = [{"role": "user", "content": f"历史@{sid}"}]
        self.subagent_focus = None


def _handler(monkeypatch, sess):
    """造一个 TaskHandler, 把会话管理器与切换通道替换成假件。"""
    cli = _FakeCli()

    class _Mgr:
        def get(self, sid):
            return sess if sess and getattr(sess, "session_id", "") == sid else None

        def __iter__(self):
            return iter([sess] if sess else [])

    monkeypatch.setattr(
        "core.multi_agent_v2.agents.subagent.types.get_session_manager",
        lambda: _Mgr(),
    )
    monkeypatch.setattr(
        "cli.subagent_view.resolve_inner_session",
        lambda x: "1b31047cec79" if str(x or "").strip() else "",
    )
    monkeypatch.setattr(
        "cli.agent_peek.resolve_recent", lambda idx: "1b31047cec79"
    )
    monkeypatch.setattr(
        "cli.agent_peek.looks_like_index", lambda x: str(x).isdigit()
    )
    # 2026-10-30 enter 实时化后, 终态切入走「铺流水快照」分支 —— mock 掉,
    # 测试不依赖真库流水 (输出断言不涉及流水内容)。
    monkeypatch.setattr(
        "cli.subagent_view.print_transcript_once", lambda *a, **k: 0
    )

    h = TaskHandler(cli)

    def _switch_to(sid):
        # 复用生产语义: 切换前清视角, 切换后调用方再设回去
        cli.subagent_focus = None
        cli.switch(sid)
        return True

    h._switch_to = _switch_to
    return h, cli


class _Sess:
    session_id = "1b31047cec79"
    parent_session_id = "3dc8de08"
    state = "error"
    task_description = "精读 13 份 Hermes 执行记录并整理"
    metadata = {
        "partial": {
            "did_read": [f"/r{i}.md" for i in range(13)],
            "did_write": [],
        }
    }


def test_enter_subagent_takes_over_input(monkeypatch, capsys):
    """切入后: session_id = 子会话, 视角标记落位, 提示"继续敲字"与回主路径。"""
    h, cli = _handler(monkeypatch, _Sess())

    asyncio.run(h._enter_subagent("1b31047c"))

    assert cli.session_id == "1b31047cec79", "切入点必须真的切进子会话（不是新开一个）"
    assert cli.chat_history and cli.chat_history[0]["content"].endswith("1b31047cec79")
    focus = cli.subagent_focus
    assert focus and focus["session_id"] == "1b31047cec79"
    assert focus["parent"] == "3dc8de08"
    out = capsys.readouterr().out
    assert "已切入子代理会话" in out
    assert "读 13 / 写 0" in out
    assert "/agent exit" in out, "必须告诉用户怎么回主会话"


def test_enter_subagent_by_index(monkeypatch, capsys):
    """`/agent enter 1` 走序号解析（用户不需要背 id）。"""
    h, cli = _handler(monkeypatch, _Sess())
    asyncio.run(h._enter_subagent("1"))
    assert cli.session_id == "1b31047cec79"


def test_exit_subagent_returns_to_parent(monkeypatch, capsys):
    """`/agent exit` 回到 parent 并清视角标记。"""
    h, cli = _handler(monkeypatch, _Sess())
    asyncio.run(h._enter_subagent("1b31047c"))
    asyncio.run(h._exit_subagent())

    assert cli.session_id == "3dc8de08"
    assert cli.subagent_focus is None
    out = capsys.readouterr().out
    assert "已回到主会话" in out


def test_exit_without_focus_is_noop(monkeypatch):
    """不在子代理视角时 /agent exit 只提示, 不乱切会话。"""
    h, cli = _handler(monkeypatch, _Sess())
    asyncio.run(h._exit_subagent())
    assert cli.session_id == "main0001"
    assert cli.switched == []


# ── TUI 底栏视角标识 ──────────────────────────────────────────────────────


class _CliWithFocus:
    session_id = "1b31047cec79"
    chat_history = []
    subagent_focus = {
        "session_id": "1b31047cec79", "parent": "3dc8de08",
        "state": "error", "task": "精读 13 份 Hermes 执行记录并整理",
    }


class _CliNoFocus:
    session_id = "3dc8de08"
    chat_history = []
    subagent_focus = None


def test_statusbar_shows_subagent_focus():
    from cli.tui_chrome import ChromeCollector, status_lines

    c = ChromeCollector(_CliWithFocus())
    c.refresh(slow=True)
    info = c.snapshot()
    assert info.focus.startswith("⛨ sub 1b31047c")
    line1 = "".join(t for _, t in status_lines(100, info)[0])
    assert "⛨ sub 1b31047c" in line1
    # 标题也要标明是子代理, 不能让人误以为是主会话
    assert "子代理" in status_lines(100, info)[0][0][1] or "⛨" in info.title


def test_statusbar_no_focus_for_main_session():
    """主会话: 绝不出现 ⛨ 段 (零回归)。"""
    from cli.tui_chrome import ChromeCollector, status_lines

    c = ChromeCollector(_CliNoFocus(), repo_dir=".")
    c.refresh(slow=True)
    info = c.snapshot()
    assert info.focus == ""
    line1 = "".join(t for _, t in status_lines(100, info)[0])
    assert "⛨" not in line1


# ── /switch <子代理 id> 与 /agent enter 等价 (用户: "Switch 也是一样的") ─────


def test_switch_into_subagent_session_sets_focus(tmp_path, monkeypatch):
    """直接 /switch 一个挂了父指针的会话 → 自动进子代理视角 (底栏出 ⛨)。"""
    from cli.command_parser import CommandType, ParsedCommand
    from cli.handlers.session_handler import SessionHandler
    from core.conversation_threads import ConversationThread, ConversationThreadManager

    sub = ConversationThread(
        thread_id="1b31047cec79", display_name="精读 13 份",
        status="error", parent_id="3dc8de08",
        task_summary="精读 13 份 Hermes 执行记录并整理",
    )

    class _Mgr:
        _db = None

        def resolve_session_id(self, target):
            return ("1b31047cec79", []) if str(target).startswith("1b31") else (None, [])

        def switch_to(self, sid, load_history=True):
            return sub

        def session_title(self, sid):
            return "精读 13 份"

    class _Cli:
        session_id = "3dc8de08"
        chat_history = []
        subagent_focus = None

    cli = _Cli()
    h = SessionHandler(cli)
    monkeypatch.setattr(
        "cli.handlers.session_handler._resolve_thread_manager", lambda _cli: _Mgr()
    )
    monkeypatch.setattr(
        "core.conversation_threads.load_thread_messages",
        lambda *a, **k: [{"role": "user", "content": "把 13 份读一下"}],
    )
    monkeypatch.setattr(
        "cli.handlers.session_handler._sync_web_sessions", lambda mgr: 0
    )
    # 绕过 "会话是否存在" 的展示逻辑 (本用例只锁视角标记)
    monkeypatch.setattr(
        "core.conversation_threads.describe_session_status", lambda *a, **k: ("未完成", False)
    )
    monkeypatch.setattr(
        "core.conversation_threads.session_transcript", lambda *a, **k: []
    )

    pc = ParsedCommand()
    pc.command_type = CommandType.SWITCH
    pc.action = "1b31047c"
    h.handle_switch(pc)

    assert cli.session_id == "1b31047cec79"
    focus = cli.subagent_focus
    assert focus and focus["parent"] == "3dc8de08"
    assert focus["session_id"] == "1b31047cec79"

