# 回归守卫: pt_app 面板滚动窗口 + prompt 前缀 (2026-10-06)
#
# Bug 1: 命令面板无滚动窗口 — 47 条命令只显示前 14 条, 光标循环到 15+ 时
#        选中行渲染不出来 (窗口停住), 用户以为"按到头了不循环"。
#        修: 固定 12 条可见区 + 光标出窗自动滚 (对齐 model panel 的 _model_scroll 语义)。
#
# Bug 2: prompt_toolkit 提示符前面显示 Raw Rich 标签 [rgb(153,153,153)]b2f261[/rgb...]
#        修: _status_formatted_text 剥掉 Rich [rgb(...)] 标签, 用 ("tags", plain) 元组渲染。

import re
import unittest.mock as mock


# ── Bug 1: 滚动窗口 ─────────────────────────────────────────────────────────

def test_command_panel_has_scroll_window():
    """命令面板渲染用滚动窗口 (start 随 _cmd_cursor 滚动), 不是 match[:14] 固定切片。"""
    import inspect
    from cli import pt_app
    src = inspect.getsource(pt_app)
    # 新逻辑: _PAGE + start 计算
    assert "_PAGE = 12" in src, "滚动窗口 _PAGE 常量缺失"
    assert "start = max(0, min(self._cmd_cursor" in src, "滚动窗口 start 计算缺失"
    # 旧逻辑 (match[:14]) 必须已删除
    assert "match[:14]" not in src, "旧固定切片 match[:14] 仍在 — 滚动窗口未生效"


def test_panel_move_wraps_to_top():
    """_panel_move: 按到最后一项再按 down → 循环回第一项 (取模运算)。"""
    import inspect
    from cli import pt_app
    src = inspect.getsource(pt_app.PTInputSession._panel_move)
    assert "(self._cmd_cursor + delta) % len(match)" in src, \
        "命令面板 _panel_move 缺取模循环"
    assert "(self._model_cursor + delta) % len(items)" in src, \
        "模型面板 _panel_move 缺取模循环"


def test_sync_panel_height_command_is_15():
    """命令面板高度固定 15 行 (12 条可见 + 3 行头尾), 不随命令总数膨胀。"""
    import inspect
    from cli import pt_app
    src = inspect.getsource(pt_app.PTInputSession._sync_panel_height)
    assert "h = 15" in src, "命令面板高度应固定 15 行"
    assert "min(n + 3, 18)" not in src, "旧高度公式 (随 n 膨胀) 仍在"


# ── Bug 2: prompt 前缀 Rich 标签泄漏 ────────────────────────────────────────

def test_prompt_prefix_no_raw_rich_tags():
    """_status_formatted_text 用 _tag_text_plain() (纯文本), 不含 Raw [rgb(...)] 标签。"""
    import inspect
    from cli import pt_app
    src = inspect.getsource(pt_app.PTInputSession._status_formatted_text)
    # 必须调用 _tag_text_plain (纯文本标签), 不能直接调用 _tag_text (Rich 标签版)
    assert "_tag_text_plain" in src, "应调 _tag_text_plain (纯文本), 防止 [rgb(...)] 泄漏"
    # 旧的 HTML(f"<tags>{tags}</tags>") 直接塞 Raw 字符串的方式必须已删除
    assert '<tags>' not in src.replace('"<tags>"', ''), \
        "Raw Rich tags 仍直接塞进 HTML — 前缀会显示 [rgb(...)]"


def test_prompt_prefix_strips_rgb_tags():
    """_status_formatted_text 直接调 build_context_tags_plain — 无 Raw [rgb(...)] 标签。"""
    import unittest.mock as mock
    from cli import pt_app

    cli = mock.Mock()
    cli.session_id = "b2f261"
    cli.chat_mode = True
    cli.debug_mode = False
    cli.current_mcp_server = "github_mcp"

    session = pt_app.PTInputSession.__new__(pt_app.PTInputSession)
    session.cli = cli

    tags = session._tag_text_plain()
    assert tags.strip() == "b2f261 CHAT MCP", f"纯文本标签错误: {tags!r}"
    assert "[" not in tags, "纯文本标签里不应有 [ ] 标记"
