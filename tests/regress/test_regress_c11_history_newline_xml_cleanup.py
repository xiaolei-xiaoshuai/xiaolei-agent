"""回归守卫: C11 完整历史日志铺屏 — 换行符分行 + XML 标签清洗。

根因: session_handler.py C11 渲染用 append_line 存入含 \n 的 content，
append_line 不按 \n 分行，换行符被原样保留，渲染时显示为 ^J；
<workflow_context> 等编排注入的 XML 标签未被清洗，原样漏进日志区。

修复: 在 C11 渲染循环中
  1. 按 \n 拆成多行，每行单独 append_line，避免 ^J；
  2. 清洗 <workflow_context> 等系统 XML 标签。
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler

_REPO = Path(__file__).resolve().parents[2]


def _make_thread(thread_id="s1"):
    return SimpleNamespace(
        thread_id=thread_id,
        status="completed",
        last_active_at="2026-11-18 14:00:00",
        model_override=None,
        turn_count=2,
        message_count=3,
        parent_id="",
        display_name="测试会话",
        task_summary="",
    )


class _FakeBuffer:
    """C11 TUI 分支用到的 LogBuffer 面 (append_line) 最小桩。"""

    def __init__(self):
        self.lines = []

    def clear(self):
        self.lines.clear()

    def append_line(self, text):
        self.lines.append(text)


def _install_stubs(monkeypatch, mgr, cli, entries, transcript=None):
    """把 handle_switch 内部的 from-import 全部拦住, 不碰真 DB / 真 TUI / 真账本."""
    import core.conversation_threads as ct
    import core.memory.conversation_ledger as cl
    import cli.handlers.session_handler as sh

    monkeypatch.setattr(ct, "load_session_view", lambda *a, **k: [])
    monkeypatch.setattr(ct, "load_thread_messages", lambda *a, **k: [])
    monkeypatch.setattr(
        ct, "session_transcript",
        lambda *a, **k: (transcript if transcript is not None else []))
    monkeypatch.setattr(
        ct, "describe_session_status", lambda *a, **k: ("已完成", False))
    monkeypatch.setattr(
        cl, "session_entries", lambda sid, uid, newest_first=False: entries)
    monkeypatch.setattr(sh, "_resolve_thread_manager", lambda cli_: mgr)

    mgr.resolve_session_id.return_value = ("s1", [])
    mgr.switch_to.return_value = _make_thread("s1")
    mgr.session_title.return_value = "测试会话"
    mgr.session_overview.return_value = {"items": [{"id": "s1", "is_child": False}]}

    cli.session_id = ""
    cli.chat_history = []
    cli.user_id = "u"
    cli.subagent_focus = None
    return cli


def _run_switch(monkeypatch, entries, buf, transcript=None):
    """走真解析器 (/switch s1) → handle_switch → C11 TUI 渲染进 buf。"""
    import cli.tui_bridge as tb

    mgr = MagicMock()
    cli = MagicMock()
    _install_stubs(monkeypatch, mgr, cli, entries, transcript=transcript)
    monkeypatch.setattr(tb, "_tui_log_buffer", lambda: buf)
    parsed = CommandParser().parse("/switch s1")
    SessionHandler(cli).handle_switch(parsed)
    return cli, buf


class TestC11HistoryNewlineAndXml:
    def test_newline_split_into_multiple_lines_no_caret_j(self, monkeypatch):
        """content 里的 \n 应被拆成多行 append_line，不渲染成 ^J。"""
        buf = _FakeBuffer()
        entries = [
            {"role": "user", "ts": "2026-11-19T19:15:00",
             "content": "第一行\n\n第三行", "session_id": "s1"},
        ]
        _run_switch(monkeypatch, entries, buf)
        joined = "\n".join(buf.lines)
        assert "^J" not in joined, f"不应出现 ^J 转义: {joined!r}"
        assert any("第一行" in l for l in buf.lines), buf.lines
        assert any("第三行" in l for l in buf.lines), buf.lines

    def test_workflow_context_xml_stripped(self, monkeypatch):
        """<workflow_context> 等编排注入的 XML 标签应被清洗，不进日志区。"""
        buf = _FakeBuffer()
        entries = [
            {"role": "assistant", "ts": "2026-11-19T19:15:00",
             "content": "正文内容<workflow_context>\n## 全局任务\n写入报告</workflow_context>尾巴",
             "session_id": "s1"},
        ]
        _run_switch(monkeypatch, entries, buf)
        joined = "\n".join(buf.lines)
        assert "workflow_context" not in joined, f"不应残留 workflow_context: {joined!r}"
        assert "正文内容" in joined, buf.lines
        assert "尾巴" in joined, buf.lines

    def test_tool_role_content_shown_without_identity(self, monkeypatch):
        """role=tool 条目只渲染内容本身，不再带 ⚙ 工具名 / 时间戳等身份标识
        （用户要求：只要是时间和身份，都关闭，只保留内容）。"""
        buf = _FakeBuffer()
        entries = [
            {"role": "tool", "ts": "2026-11-19T19:15:00",
             "content": "[path=/tmp/a.py → ✅]", "session_id": "s1",
             "tool": "write_file", "tool_success": True},
        ]
        _run_switch(monkeypatch, entries, buf)
        joined = "\n".join(buf.lines)
        assert "[path=/tmp/a.py → ✅]" in joined, f"工具内容应被显示: {joined!r}"
        assert "⚙" not in joined, f"身份标识 ⚙ 已关闭，不应出现: {joined!r}"
        assert "\x1b[33m" not in joined, f"随身份标识一并去掉的 ANSI 颜色不应出现: {joined!r}"
