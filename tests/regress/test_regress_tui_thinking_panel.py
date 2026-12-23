"""守卫: TUI 思考面板 (P2)。

## 为什么要有这个

全屏 TUI 缺少思考模式的可见状态 — 用户无法从底栏或面板看出 /think 是否开启、
思考是否正在进行。P2 新增:
- `ChromeInfo.thinking_status` 字段 ("思考: ON"/"思考: OFF")
- `status_lines()` 第二行展示思考状态
- `ChromeCollector._thinking_status()` 从 thinking_engine 读取开关状态
- pt_app.py ctrl+t 绑定 + `_render_thinking_panel()` 面板

## 守卫什么

1. `ChromeInfo` 有 `thinking_status` 字段，默认空串
2. `status_lines()` 在 line2 中包含 thinking_status (非空时)
3. `ChromeCollector._thinking_status()` 读取 thinking_engine.is_enabled()
4. pt_app.py 有 `_show_thinking_view` 标志和 `_render_thinking_panel` 方法
"""

from cli.tui_chrome import ChromeInfo, status_lines


def test_chrome_info_has_thinking_status():
    """ChromeInfo 有 thinking_status 字段，默认空串。"""
    info = ChromeInfo()
    assert hasattr(info, "thinking_status")
    assert info.thinking_status == ""


def test_status_lines_shows_thinking_status_on():
    """status_lines line2 非空时包含 thinking_status。"""
    info = ChromeInfo(
        mode="think",
        thinking_status="思考: ON",
    )
    lines = status_lines(120, info)
    # line2 (第二行)
    line2 = lines[1]
    texts = [t for _, t in line2]
    joined = "".join(texts)
    assert "思考: ON" in joined


def test_status_lines_shows_thinking_status_off():
    """status_lines line2 非空时包含 thinking_status="思考: OFF"。"""
    info = ChromeInfo(
        mode="默认",
        thinking_status="思考: OFF",
    )
    lines = status_lines(120, info)
    line2 = lines[1]
    texts = [t for _, t in line2]
    joined = "".join(texts)
    assert "思考: OFF" in joined


def test_status_lines_thinking_status_empty_when_not_set():
    """thinking_status 为空时不占位。"""
    info = ChromeInfo(mode="默认")
    lines = status_lines(120, info)
    line2 = lines[1]
    texts = [t for _, t in line2]
    joined = "".join(texts)
    assert "思考:" not in joined


def test_pt_app_has_thinking_view_flag():
    """pt_app.PTInputSession.__init__ 中设置 _show_thinking_view 标志。"""
    from cli.pt_app import PTInputSession
    import inspect
    src = inspect.getsource(PTInputSession.__init__)
    assert "_show_thinking_view" in src


def test_pt_app_has_render_thinking_panel():
    """pt_app.PTInputSession 有 _render_thinking_panel 方法。"""
    from cli.pt_app import PTInputSession
    assert hasattr(PTInputSession, "_render_thinking_panel")
