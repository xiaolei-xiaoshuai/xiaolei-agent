# 回归守卫: 底栏会话 ID 全显, 不再是前 6 位前缀 (2026-12-19 用户现场)
#
# 现场: 全屏 TUI 底栏运行行最右显示 "0fa9f0" — 只是会话 sid 的前 6 位,
#       会话显示不全。根因在 cli/prompt.py 的两个标签构造器都切了
#       session_id[:6] (会话 sid 恒为 8 位 hex, uuid4().hex[:8]),
#       pt_app._status_lines 的 right2 走 build_context_tags_plain, 于是
#       底栏最右永远少 2 位。
#
# 修法: build_context_tags / build_context_tags_plain 全显 session_id。
#       会话 id 全仓统一 8 位 (enhanced_cli / conversation_threads /
#       spawn 的 orch batch 都是 uuid4 前 8 位 hex), 全显不占宽。

import inspect
import unittest.mock as mock

from types import SimpleNamespace
from typing import Any


# ── 根因: prompt.py 两个构造器不许再切 [:6] ───────────────────────────────

def test_plain_tags_full_session_id():
    """build_context_tags_plain: 8 位 sid 全显, 前缀截断不允许回来。"""
    from cli.prompt import build_context_tags_plain
    cli = mock.Mock()
    cli.session_id = "0fa9f0ab"
    cli.chat_mode = True
    cli.debug_mode = False
    cli.current_mcp_server = "github_mcp"
    tags = build_context_tags_plain(cli)
    assert tags.strip() == "0fa9f0ab CHAT MCP", f"会话 id 被截断: {tags!r}"


def test_plain_tags_full_session_id_longer_id():
    """比 8 位长的 sid (如完整 uuid) 也全显 — 口径是「完整」不是「8 位」。"""
    from cli.prompt import build_context_tags_plain
    cli = mock.Mock()
    cli.session_id = "abcdef123456"
    cli.chat_mode = False
    cli.debug_mode = False
    cli.current_mcp_server = None
    assert build_context_tags_plain(cli).strip() == "abcdef123456"


def test_rich_tags_full_session_id():
    """Rich 标记版 (非 TUI 提示符前缀) 同口径全显, 两套标签语言不分叉。"""
    from cli.prompt import build_context_tags
    cli = mock.Mock()
    cli.session_id = "0fa9f0ab"
    cli.chat_mode = False
    cli.debug_mode = False
    cli.current_mcp_server = None
    tags = build_context_tags(cli)
    assert "0fa9f0ab" in tags, f"Rich 标签版截断了会话 id: {tags!r}"
    # 截断形态: 6 位前缀后紧跟闭合标记 "[/" (如 "0fa9f0[/rgb(...)]") — 不允许
    assert "0fa9f0[" not in tags, f"Rich 标签版仍是 6 位前缀: {tags!r}"


def test_empty_session_id_no_crash():
    """session_id 为 None/空 → 无 sid 标签, 不崩。"""
    from cli.prompt import build_context_tags_plain
    cli = mock.Mock()
    cli.session_id = None
    cli.chat_mode = False
    cli.debug_mode = False
    cli.current_mcp_server = None
    assert build_context_tags_plain(cli) == ""


def test_prompt_source_no_six_slice():
    """结构守卫: cli/prompt.py 里 session_id[:6] 不得回来 (语义换防, 用例未删)。"""
    from cli import prompt
    src = inspect.getsource(prompt)
    assert "session_id[:6]" not in src, "会话 id 又被切回 6 位前缀 — 底栏显示不全"


# ── 端到端: pt_app._status_lines 运行行最右 = 完整 sid ─────────────────────

def _bare_session(sid: str) -> Any:
    """__new__ 裸 PTInputSession + 手工挂齐 _status_lines 要读的属性。"""
    from cli import pt_app
    from cli.tui_chrome import ChromeInfo
    cli = mock.Mock()
    cli.session_id = sid
    cli.chat_mode = False
    cli.debug_mode = False
    cli.current_mcp_server = None
    s = pt_app.PTInputSession.__new__(pt_app.PTInputSession)
    s.cli = cli
    s._chrome = None
    s._chrome_info = ChromeInfo()
    s._ask_question = ""
    s._show_pick_panel = False
    s._pick_custom = False
    s._pick_multi = False
    s._input_buffer = SimpleNamespace(text="")
    s._view_focus_sid = ""
    s._show_fleet_view = False
    s._dispatch_task = None
    s._log_control = None
    s._fleet_state = SimpleNamespace()
    return s


def test_status_lines_right_side_full_sid():
    """底栏第二行最右渲染出完整 8 位 sid (旧行为只有前 6 位 "0fa9f0")。"""
    s = _bare_session("0fa9f0ab")
    lines = s._status_lines(80)
    assert len(lines) == 2, "状态栏必须是两行 (数据行 + 运行行)"
    text2 = "".join(t for _, t in lines[1]).rstrip()
    assert text2.endswith("0fa9f0ab"), f"运行行最右不是完整 sid: {text2!r}"
    # 截断形态会以 "0fa9f0" (恰好 6 位) 结尾 — 显式排除
    assert not text2.endswith("0fa9f0")


def test_status_lines_empty_sid_no_right_block():
    """无会话 sid 时运行行不带尾部标签块, 不崩。"""
    s = _bare_session("")
    lines = s._status_lines(80)
    text2 = "".join(t for _, t in lines[1]).rstrip()
    assert " " * 3 not in text2, f"空 sid 不该残留占位空格: {text2!r}"
