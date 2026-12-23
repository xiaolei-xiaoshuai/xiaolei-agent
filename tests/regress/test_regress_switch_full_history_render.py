# tests/regress/test_regress_switch_full_history_render.py
# tests/regress/test_regress_switch_full_history_render.py
"""C11 / 用户现场 — /switch（或左键）切进会话后，主面板要渲染该会话 JSONL 账本
里完完整整的全部历史日志（含 tool 流水），而不只是最近 10 条压缩单行。

对齐 OpenCode / Claude Code 左侧选会话直接跳进去的体验。

新增（清洗）：session_entries 返回的条目里会夹着 llm_round / execute_shell
等机器内部记录，渲染前必须清洗掉，只保留 user / assistant / tool 三类
对话条目；统计数字也按清洗后的对话条目数。若清洗后无对话条目（账本
里只有机器记录），回落旧的 session_transcript 压缩显示。

守卫：
  ① TUI 活跃时：session_entries 的全部条目（旧→新）逐条落进 LogBuffer；
  ② 非 TUI 时：print_info 把完整历史打到 stdout；
  ③ 角色 / 时间戳 / 内容原样保留，不做 sanitize 过滤（用户要的是“完完整整”）；
  ④ llm_round / execute_shell 等机器记录被清洗掉，不出现在渲染结果里；
  ⑤ 统计字面量反映清洗后的对话条目数，而非原始账本条目数；
  ⑥ 全是机器记录时回落到 session_transcript 压缩显示。

注意：不写真账本（避免进程级 _recent_writes / HISTORY_ROOT 全局态污染其它测试），
session_entries 的数据层行为已由 test_regress_switch_jsonl_first.py 独立守卫。
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cli.handlers.session_handler import SessionHandler
from cli.command_parser import ParsedCommand


class _FakeBuffer:
    def __init__(self):
        self.lines = []

    def clear(self):
        self.lines.clear()

    def append_line(self, text):
        self.lines.append(text)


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


def _install_stubs(monkeypatch, mgr, cli, entries):
    """把 handle_switch 内部的 from-import 全部拦住，避免碰真 DB / 真 TUI / 真账本。"""
    import core.conversation_threads as ct
    import core.memory.conversation_ledger as cl
    import cli.tui_bridge as tb
    import cli.handlers.session_handler as sh

    monkeypatch.setattr(ct, "load_session_view", lambda *a, **k: [])
    monkeypatch.setattr(ct, "load_thread_messages", lambda *a, **k: [])
    monkeypatch.setattr(ct, "session_transcript", lambda *a, **k: [])
    monkeypatch.setattr(ct, "describe_session_status", lambda *a, **k: ("已完成", False))
    monkeypatch.setattr(cl, "session_entries", lambda sid, uid, newest_first=False: entries)
    # _resolve_thread_manager 只认真实 ConversationThreadManager，裸 MagicMock 会被
    # 回落到真单例 → 单例里没有 "s1"，会报"会话不存在"。这里直接返回注入的 mgr。
    monkeypatch.setattr(sh, "_resolve_thread_manager", lambda cli: mgr)

    mgr.resolve_session_id.return_value = ("s1", [])
    mgr.switch_to.return_value = _make_thread("s1")
    mgr.session_title.return_value = "测试会话"
    mgr.session_overview.return_value = {"items": [{"id": "s1", "is_child": False}]}

    cli.session_id = ""
    cli.chat_history = []
    cli.user_id = "u"
    cli.thread_manager = mgr
    cli.subagent_focus = None


@pytest.fixture
def entries():
    """session_entries 返回的全部条目（旧→新，含 user / assistant / tool 及 llm_round
    / execute_shell 等机器记录，用于验证清洗）。"""
    return [
        {"role": "user", "ts": "2026-11-18T14:00:00", "content": "写个快排", "session_id": "s1"},
        {"role": "llm_round", "ts": "2026-11-18T14:00:01",
         "content": '{"phase": "invoking", "step": 1, "round": 1}', "session_id": "s1"},
        {"role": "assistant", "ts": "2026-11-18T14:00:05", "content": "好的，这是快排", "session_id": "s1"},
        {"role": "tool", "ts": "2026-11-18T14:00:06", "content": "write_file → /tmp/qsort.py",
         "session_id": "s1", "tool": "write_file", "tool_success": True},
        {"role": "execute_shell", "ts": "2026-11-18T14:00:07",
         "content": "[cmd=ls → exit 0]", "session_id": "s1"},
        {"role": "assistant", "ts": "2026-11-18T14:00:10", "content": "已交付 qsort.py", "session_id": "s1"},
    ]


def test_tui_renders_all_entries_including_tool(monkeypatch, entries):
    buf = _FakeBuffer()
    monkeypatch.setattr("cli.tui_bridge._tui_log_buffer", lambda: buf)

    mgr = MagicMock()
    cli = MagicMock()
    _install_stubs(monkeypatch, mgr, cli, entries)

    parsed = ParsedCommand()
    parsed.action = "s1"
    parsed.params = {}
    SessionHandler(cli).handle_switch(parsed)

    joined = "\n".join(buf.lines)
    assert "完整历史日志" in joined
    # 清洗后只保留 4 条对话（user/assistant/tool/assistant），2 条机器记录被过滤
    assert "共 4 条对话" in joined
    assert "写个快排" in joined
    assert "好的，这是快排" in joined
    assert "已交付 qsort.py" in joined
    assert "write_file" in joined
    # 机器记录被清洗掉，不应出现在输出里
    assert "llm_round" not in joined
    assert "execute_shell" not in joined
    assert '{"phase": "invoking"' not in joined
    # 旧→新顺序：user 在前，最后一条 assistant 在后
    user_idx = next(i for i, l in enumerate(buf.lines) if "写个快排" in l)
    last_idx = next(i for i, l in enumerate(buf.lines) if "已交付 qsort.py" in l)
    assert user_idx < last_idx


def test_non_tui_prints_full_history(monkeypatch, entries, capsys):
    monkeypatch.setattr("cli.tui_bridge._tui_log_buffer", lambda: None)

    mgr = MagicMock()
    cli = MagicMock()
    _install_stubs(monkeypatch, mgr, cli, entries)

    parsed = ParsedCommand()
    parsed.action = "s1"
    parsed.params = {}
    SessionHandler(cli).handle_switch(parsed)

    out = capsys.readouterr().out
    assert "完整历史日志" in out
    assert "共 4 条对话" in out
    assert "写个快排" in out
    assert "已交付 qsort.py" in out
    # 机器记录被清洗掉，不应出现在输出里
    assert "llm_round" not in out
    assert "execute_shell" not in out


def test_clean_count_reflects_dialog_only(monkeypatch, entries):
    """统计字面量反映清洗后的对话条目数（4），而非原始账本条目数（6）。"""
    buf = _FakeBuffer()
    monkeypatch.setattr("cli.tui_bridge._tui_log_buffer", lambda: buf)

    mgr = MagicMock()
    cli = MagicMock()
    _install_stubs(monkeypatch, mgr, cli, entries)

    parsed = ParsedCommand()
    parsed.action = "s1"
    parsed.params = {}
    SessionHandler(cli).handle_switch(parsed)

    joined = "\n".join(buf.lines)
    # 原始账本 6 条，清洗后 4 条对话 → 必须是 "共 4 条对话"，绝不能是 "共 6 条"
    assert "共 4 条对话" in joined
    assert "共 6 条" not in joined


def test_all_machine_records_falls_back_to_transcript(monkeypatch, capsys):
    """账本里只有 llm_round / execute_shell，没有对话条目 → 回落 session_transcript 压缩显示。"""
    monkeypatch.setattr("cli.tui_bridge._tui_log_buffer", lambda: None)

    mgr = MagicMock()
    cli = MagicMock()
    _install_stubs(monkeypatch, mgr, cli, [
        {"role": "llm_round", "ts": "2026-11-18T14:00:01",
         "content": '{"phase": "invoking"}', "session_id": "s1"},
        {"role": "execute_shell", "ts": "2026-11-18T14:00:02",
         "content": "[cmd=ls → exit 0]", "session_id": "s1"},
    ])
    # 让 session_transcript 返回非空窗口，触发回落分支里的压缩显示
    import core.conversation_threads as ct
    monkeypatch.setattr(ct, "session_transcript",
                        lambda *a, **k: [{"role": "user", "text": "旧会话残留"}] )

    parsed = ParsedCommand()
    parsed.action = "s1"
    parsed.params = {}
    SessionHandler(cli).handle_switch(parsed)

    out = capsys.readouterr().out
    # 回落走压缩显示，不再渲染 llm_round / execute_shell
    assert "llm_round" not in out
    assert "execute_shell" not in out
    assert "── 上次对话 ──" in out
    assert "旧会话残留" in out
