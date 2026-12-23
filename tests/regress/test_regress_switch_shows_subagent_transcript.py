"""回归守卫: /switch 查子代理最近会话, 终态铺快照而不轮询卡输入框.

背景 (2026-11-06 用户现场):
  任务已完成, 但用户敲 /switch / agent 看子代理最近会话时, 旧路径要么把子代理
  会话排除在 /switch 选择器外, 要么 /agent enter 对终态子代理仍走 watch 轮询,
  导致输入框卡住、命令排队、回退 Rich。

本守卫锁三件事:
  1. 裸 /switch 的 TUI 选择器包含子代理会话 (include_children=True);
  2. 文本回退自动切换时, 子代理会话不参与唯一顶层会话自动选择;
  3. /switch <终态子代理 id> 会铺 print_transcript_once 快照, 不提示实时 watch.
"""
from __future__ import annotations

from unittest import mock

from cli.command_parser import CommandType, ParsedCommand
from cli.handlers.session_handler import SessionHandler
from core.conversation_threads import ConversationThread


def _mgr(items):
    class _Mgr:
        _db = None
        _items = items

        def session_overview(self, limit=15, **kwargs):
            return {
                "items": self._items,
                "total_sessions": len(self._items),
                "total_running": 0,
                "total_with_content": len(self._items),
            }
    return _Mgr()


def _thread(status="completed", parent_id="parent001"):
    th = ConversationThread(
        thread_id="sub0001",
        display_name="子任务",
        status=status,
        parent_id=parent_id,
        task_summary="查最近子代理",
    )
    th.model_override = None
    th.message_count = 3
    th.turn_count = 1
    th.last_active_at = "2026-11-06 12:00:00"
    return th


def test_bare_switch_picker_includes_subagent_sessions():
    """裸 /switch picker 必须把子代理会话列进去 (include_children=True)。"""
    import cli.handlers.session_handler as sh

    items = [
        {"id": "top1", "is_child": False, "label": "运行", "title": "主任务",
         "turns": 2, "rows": 8, "last_activity": "2026-11-06 10:00:00"},
        {"id": "sub1", "is_child": True, "label": "完成", "title": "子任务",
         "turns": 1, "rows": 5, "last_activity": "2026-11-06 11:00:00"},
    ]

    class _RecordingMgr:
        _db = None
        calls = []

        def session_overview(self, limit=15, **kwargs):
            self.calls.append(kwargs)
            return {"items": items, "total_sessions": len(items)}

    with mock.patch("cli.handlers.session_handler._is_interactive", return_value=True), \
         mock.patch("cli.curses_ui.curses_radiolist", return_value=1), \
         mock.patch("cli.handlers.session_handler._overview_rows",
                    side_effect=lambda its, cur, width, **kw: [
                        (it, f"{it['id']} {it['title']}") for it in its
                    ]):
        mgr = _RecordingMgr()
        handled, picked = sh._pick_session(mgr, "", include_children=True)

    assert handled is True
    assert picked == "sub1"
    assert mgr.calls, "picker must call session_overview"
    assert mgr.calls[0].get("include_children") is True
    assert mgr.calls[0].get("include_empty") is False


def test_bare_switch_text_fallback_does_not_auto_switch_child():
    """文本回退: 顶层线只有 1 条才自动切; 子代理会话不参与自动选择。"""
    import cli.handlers.session_handler as sh

    cli = mock.MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.subagent_focus = None

    top = {"id": "top1", "is_child": False, "label": "运行", "title": "主任务",
           "turns": 1, "rows": 1, "last_activity": "2026-11-06 09:00:00"}
    sub = {"id": "sub1", "is_child": True, "label": "完成", "title": "子任务",
           "turns": 1, "rows": 1, "last_activity": "2026-11-06 10:00:00"}

    def _resolve(target):
        target = str(target)
        if target.startswith("top1"):
            return ("top1", [])
        if target.startswith("sub1"):
            return ("sub1", [])
        return (None, [])

    switched = []

    def _switch_to(sid, load_history=True):
        switched.append(sid)
        th = _thread(status="completed")
        th.thread_id = sid
        return th

    mgr = _mgr([top, sub])
    mgr.resolve_session_id = _resolve
    mgr.switch_to = _switch_to
    mgr.session_title = lambda sid: "主任务"

    with mock.patch("cli.handlers.session_handler._is_interactive", return_value=False), \
         mock.patch("cli.handlers.session_handler._pick_session", return_value=(False, None)), \
         mock.patch("cli.handlers.session_handler._resolve_thread_manager", return_value=mgr), \
         mock.patch("cli.handlers.session_handler._sync_web_sessions", return_value=0), \
         mock.patch("core.conversation_threads.load_thread_messages", return_value=[]), \
         mock.patch("core.conversation_threads.describe_session_status", return_value=("完成", False)), \
         mock.patch("core.conversation_threads.session_transcript", return_value=[]), \
         mock.patch("cli.handlers.session_handler._render_session_overview",
                    return_value={"items": []}) as render:
        SessionHandler(cli).handle_switch(ParsedCommand())

    # 顶层线只有 1 条 → 直接自动切, 不打印会话列表 (render 不应被调).
    assert cli.session_id == "top1"
    assert switched == ["top1"]
    render.assert_not_called()


def test_switch_terminal_subagent_shows_transcript_not_watch():
    """/switch 进终态子代理 → 铺 print_transcript_once 快照, 不提示 watch。"""
    cli = mock.MagicMock()
    cli.session_id = "parent001"
    cli.chat_history = []
    cli.subagent_focus = None

    mgr = _mgr([])
    mgr.resolve_session_id = lambda t: ("sub0001", []) if str(t).startswith("sub0") else (None, [])
    mgr.switch_to = lambda sid, load_history=True: _thread(status="completed")
    mgr.session_title = lambda sid: "子任务"

    pc = ParsedCommand()
    pc.command_type = CommandType.SWITCH
    pc.action = "sub0001"
    pc.remaining = ""

    with mock.patch("cli.handlers.session_handler._is_interactive", return_value=False), \
         mock.patch("cli.handlers.session_handler._pick_session", return_value=(False, None)), \
         mock.patch("cli.handlers.session_handler._resolve_thread_manager", return_value=mgr), \
         mock.patch("cli.handlers.session_handler._sync_web_sessions", return_value=0), \
         mock.patch("core.conversation_threads.load_thread_messages", return_value=[]), \
         mock.patch("core.conversation_threads.describe_session_status", return_value=("完成", False)), \
         mock.patch("core.conversation_threads.session_transcript", return_value=[]), \
         mock.patch("cli.subagent_view._subagent_state", return_value="completed"), \
         mock.patch("cli.subagent_view.print_transcript_once", return_value=2) as transcript:
        SessionHandler(cli).handle_switch(pc)

    transcript.assert_called_once_with("sub0001", limit=40, full=False)
    assert cli.session_id == "sub0001"
    assert cli.subagent_focus["session_id"] == "sub0001"
    assert cli.subagent_focus["parent"] == "parent001"


def test_switch_running_subagent_hints_watch_not_transcript():
    """/switch 进在跑子代理 → 不铺快照, 提示 /agent watch 实时跟。"""
    cli = mock.MagicMock()
    cli.session_id = "parent001"
    cli.chat_history = []
    cli.subagent_focus = None

    mgr = _mgr([])
    mgr.resolve_session_id = lambda t: ("sub0001", []) if str(t).startswith("sub0") else (None, [])
    mgr.switch_to = lambda sid, load_history=True: _thread(status="running")
    mgr.session_title = lambda sid: "子任务"

    pc = ParsedCommand()
    pc.command_type = CommandType.SWITCH
    pc.action = "sub0001"
    pc.remaining = ""

    with mock.patch("cli.handlers.session_handler._is_interactive", return_value=False), \
         mock.patch("cli.handlers.session_handler._pick_session", return_value=(False, None)), \
         mock.patch("cli.handlers.session_handler._resolve_thread_manager", return_value=mgr), \
         mock.patch("cli.handlers.session_handler._sync_web_sessions", return_value=0), \
         mock.patch("core.conversation_threads.load_thread_messages", return_value=[]), \
         mock.patch("core.conversation_threads.describe_session_status", return_value=("运行", False)), \
         mock.patch("core.conversation_threads.session_transcript", return_value=[]), \
         mock.patch("cli.subagent_view._subagent_state", return_value="running"), \
         mock.patch("cli.subagent_view.print_transcript_once") as transcript, \
         mock.patch("cli.handlers.session_handler.print_info") as info:
        SessionHandler(cli).handle_switch(pc)

    transcript.assert_not_called()
    assert any("/agent watch sub0001" in str(c.args[0]) for c in info.call_args_list if c.args)
