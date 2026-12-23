"""回归守卫: /agent list 交互终端下走 ↑↓ 挑选器, 选中看该 agent 执行流水.

本守卫锁三件事:
  1. 非交互终端 (stdin/stdout 非双 TTY) → 回落文本列表 (show_recent), 不触选择器;
  2. 交互终端 + 有记录 → 选中某条时调 show_agent(sid), sid 与序号对应一致;
  3. ESC 取消 (pick 返回 -1) → 回落文本列表, 不看流水。
"""
from __future__ import annotations

import asyncio
from unittest import mock

from cli.handlers.task_handler import TaskHandler


def _make_cli():
    cli = mock.MagicMock()
    cli.session_id = "main"
    cli.chat_history = []
    cli.subagent_focus = None
    return cli


def _rows():
    return [
        {"session_id": "aaa111", "status": "completed", "phase": "wrapping",
         "age": "1 小时前", "messages": 18, "task": "搜索百度热搜"},
        {"session_id": "bbb222", "status": "running", "phase": "acting",
         "age": "今天 10:00", "messages": 5, "task": "生成 HTML 报告"},
    ]


def _pc():
    from cli.command_parser import CommandType, ParsedCommand
    pc = ParsedCommand()
    pc.command_type = CommandType.AGENT
    pc.action = "list"
    pc.remaining = ""
    return pc


def test_non_interactive_falls_back_to_text_list(monkeypatch):
    cli = _make_cli()
    h = TaskHandler(cli)
    seen = {"recent": 0, "agent": 0}

    async def fake_show_recent():
        seen["recent"] += 1

    async def fake_show_agent(sid, detail="flow", limit=40):
        seen["agent"] += 1

    monkeypatch.setattr("cli.handlers.task_handler._is_interactive_agent_picker",
                        lambda: False)
    monkeypatch.setattr("cli.agent_peek.show_recent", fake_show_recent)
    monkeypatch.setattr("cli.agent_peek.show_agent", fake_show_agent)

    asyncio.run(h.handle_agent(_pc()))

    assert seen["recent"] == 1
    assert seen["agent"] == 0


def test_interactive_picker_opens_flow_on_enter(monkeypatch):
    cli = _make_cli()
    h = TaskHandler(cli)
    seen = {"agent": 0, "sid": None, "pick": 0}

    async def fake_show_recent():
        pass

    async def fake_show_agent(sid, detail="flow", limit=40):
        seen["agent"] += 1
        seen["sid"] = sid

    monkeypatch.setattr("cli.handlers.task_handler._is_interactive_agent_picker",
                        lambda: True)
    monkeypatch.setattr("cli.agent_peek.recent_agents", lambda limit=20: _rows())
    monkeypatch.setattr("cli.agent_peek.show_recent", fake_show_recent)
    monkeypatch.setattr("cli.agent_peek.show_agent", fake_show_agent)
    async def _fake_offload(fn):
        return fn()
    monkeypatch.setattr("cli.tui_bridge.maybe_offload", _fake_offload)
    # _agent_picker_pick 走 curses_radiolist；模拟选中第 2 条(index=1)
    monkeypatch.setattr("cli.curses_ui.curses_radiolist",
                        lambda title, items, selected=0, **kw: 1)

    asyncio.run(h.handle_agent(_pc()))

    assert seen["agent"] == 1
    assert seen["sid"] == "bbb222"


def test_picker_esc_cancel_falls_back_to_text_list(monkeypatch):
    cli = _make_cli()
    h = TaskHandler(cli)
    seen = {"recent": 0, "agent": 0}

    async def fake_show_recent():
        seen["recent"] += 1

    async def fake_show_agent(sid, detail="flow", limit=40):
        seen["agent"] += 1

    monkeypatch.setattr("cli.handlers.task_handler._is_interactive_agent_picker",
                        lambda: True)
    monkeypatch.setattr("cli.agent_peek.recent_agents", lambda limit=20: _rows())
    monkeypatch.setattr("cli.agent_peek.show_recent", fake_show_recent)
    monkeypatch.setattr("cli.agent_peek.show_agent", fake_show_agent)
    async def _fake_offload(fn):
        return fn()
    monkeypatch.setattr("cli.tui_bridge.maybe_offload", _fake_offload)
    # ESC 取消 → curses_radiolist 返回 cancel_returns(-1)
    monkeypatch.setattr("cli.curses_ui.curses_radiolist",
                        lambda title, items, selected=0, **kw: -1)

    asyncio.run(h.handle_agent(_pc()))

    assert seen["recent"] == 1
    assert seen["agent"] == 0


def _run_pick(h):
    """测试里模拟 maybe_offload(fn): 直接调用同步挑选器."""
    return h._agent_picker_pick()
