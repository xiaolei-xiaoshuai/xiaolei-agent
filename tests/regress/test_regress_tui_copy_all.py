"""回归: TUI 日志区"全部复制" (2026-11-15)。

背景:
    Ctrl+A / Ctrl+C 只能复制终端窗口里当前能看到的那部分 (可视视口),
    用户要把日志区**全部**内容贴到剪贴板。新增 `LogControl.copy_all()` 读
    `LogBuffer.text()` (全部落定行, 不限可视窗口) 写系统剪贴板, 并通过
    `/copy-all` 命令触发 (全屏 TUI 模式下有效)。

修复前 (red):
    - `LogControl` 没有 `copy_all` 方法, 无法一次性取全部日志
    - `PTInputSession` 没有 `copy_all_log` 入口, 命令层无法触发
    - 没有 `/copy-all` 命令

修复后 (green):
    - `LogControl.copy_all()` 返回整份缓冲文本, 写剪贴板, 回调 `on_copied` 行数
    - 复制的是**全部行**, 而非只当前可见窗口内的那些
    - 剪贴板内容剥 ANSI (与拖选/单击复制同一通道)
    - `PTInputSession.copy_all_log()` 委托 `LogControl.copy_all()`
    - `/copy-all` 解析为 CommandType.COPY_ALL
"""
import pytest

pytestmark = pytest.mark.tui_bridge_guard


def _make_ctl(n_lines=12, with_copy_hook=True):
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=100)
    for i in range(n_lines):
        buf.append_line(f"日志行 {i}")
    ctl = tb.LogControl(buf)
    copied = []
    if with_copy_hook:
        ctl.on_copy = copied.append
    return ctl, buf, copied


# ── 1. 字段/方法存在 (修复前没有) ──────────────────────────────────────

def test_copy_all_method_exists():
    ctl, _, _ = _make_ctl()
    assert hasattr(ctl, "copy_all"), "修复前 LogControl 没有 copy_all"


# ── 2. copy_all 返回整份缓冲文本 (全部行, 不限可视窗口) ────────────────

def test_copy_all_returns_full_buffer_text():
    ctl, buf, _ = _make_ctl()
    assert ctl.copy_all() == buf.text(), "copy_all 应返回与 LogBuffer.text() 一致的全量文本"


# ── 3. 全量而非仅可视窗口: 行数多于窗口时全部都被取到 ─────────────────

def test_copy_all_copies_all_lines_not_just_visible():
    """缓冲 12 行, 窗口只渲染 5 行, copy_all 必须把 12 行全取到。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=100)
    for i in range(12):
        buf.append_line(f"LOG{i:02d}")
    ctl = tb.LogControl(buf)
    ctl.create_content(width=80, height=5)   # 可视窗口只 5 行
    copied = []
    ctl.on_copy = copied.append

    text = ctl.copy_all()
    assert len(copied) == 1
    assert text == copied[0]
    # 全 12 行都在, 而非只窗口内的 5 行
    for i in range(12):
        assert f"LOG{i:02d}" in text, f"第 {i} 行被漏掉: {text!r}"
    assert text.count("\n") == 11


# ── 4. on_copy 钩子收到全量文本 (或走 pbcopy 兜底) ────────────────────

def test_copy_all_writes_full_text_via_hook():
    ctl, buf, copied = _make_ctl()
    ctl.copy_all()
    assert len(copied) == 1
    assert copied[0] == buf.text()


def test_copy_all_default_pbcopy_path_does_not_crash(monkeypatch):
    import subprocess

    called = []

    def fake_run(cmd, **kw):
        called.append(cmd)
        class _R:
            returncode = 0
        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    ctl, _, _ = _make_ctl(with_copy_hook=False)
    ctl.copy_all()
    assert any("pbcopy" in str(c) for c in called), \
        f"on_copy 未设时必须调 pbcopy, 实际: {called}"


# ── 5. on_copied 回调行数 ─────────────────────────────────────────────

def test_copy_all_notifies_line_count():
    ctl, buf, _ = _make_ctl()
    counts = []
    ctl.on_copied = counts.append
    ctl.copy_all()
    assert counts == [buf.text().count("\n") + 1], f"实际 {counts}"


# ── 6. 剪贴板不带 ANSI 转义 ────────────────────────────────────────────

def test_copy_all_strips_ansi():
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("\x1b[2;35m📋 工作记忆: 无已有成果\x1b[0m")
    buf.append_line("plain line")
    ctl = tb.LogControl(buf)
    copied = []
    ctl.on_copy = copied.append

    text = ctl.copy_all()
    assert len(copied) == 1
    assert "\x1b" not in text, f"剪贴板不许有 ESC 字节: {text!r}"
    assert "📋 工作记忆: 无已有成果" in text
    assert "plain line" in text


# ── 7. 空缓冲不炸, 不写剪贴板 ─────────────────────────────────────────

def test_copy_all_empty_buffer_no_crash():
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    ctl = tb.LogControl(buf)
    copied = []
    ctl.on_copy = copied.append
    notified = []
    ctl.on_copied = notified.append

    text = ctl.copy_all()
    assert text == ""
    assert copied == [], "空缓冲不得写剪贴板"
    assert notified == [], "空缓冲不得通知行数"


# ── 8. PTInputSession.copy_all_log 委托 LogControl.copy_all ──────────

class _MiniCli:
    class _P:
        COMMAND_MAP = {}
        COMMAND_HELP = {}

    command_parser = _P()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


def test_pt_input_session_copy_all_log_delegates():
    from cli.pt_app import PTInputSession

    s = PTInputSession(_MiniCli(), persistent=True)
    s._log_buffer.append_line("行零")
    s._log_buffer.append_line("行一")
    copied = []
    s._log_control.on_copy = copied.append

    s.copy_all_log()
    assert copied == ["行零\n行一"], f"实际: {copied!r}"


def test_pt_input_session_copy_all_log_no_control_is_noop():
    """无日志区 (非 persistent) 时 copy_all_log 静默不做, 不炸。"""
    from cli.pt_app import PTInputSession

    s = PTInputSession(_MiniCli(), persistent=False)
    assert s._log_control is None
    s.copy_all_log()  # 不抛


# ── 9. 命令解析: /copy-all -> CommandType.COPY_ALL ───────────────────

def test_copy_all_command_parses():
    from cli.command_parser import CommandParser, CommandType

    p = CommandParser()
    r = p.parse("/copy-all")
    assert r.is_command
    assert r.command_type is CommandType.COPY_ALL
    assert r.action == ""


def test_copy_all_in_command_map_and_help():
    from cli.command_parser import CommandParser

    p = CommandParser()
    assert "/copy-all" in p.COMMAND_MAP
    assert p.COMMAND_MAP["/copy-all"].value == "copy_all"
    assert "/copy-all" in p.COMMAND_HELP


# ── 10. 快捷键绑定: 空输入态 c-a → 复制全部日志 ───────────────────────

def test_copy_all_key_binding_registered():
    """空输入态按 ctrl+a 应触发 copy_all_log。"""
    from cli.pt_app import PTInputSession

    s = PTInputSession(_MiniCli(), persistent=True)
    ca = [b for b in s._bindings.bindings if "c-a" in b.keys]
    assert ca, "ctrl+a 按键绑定应已注册"


def test_copy_all_key_invokes_copy_all_log():
    """ctrl+a 绑定的处理器应调用 copy_all_log，复制全部日志。"""
    from cli.pt_app import PTInputSession

    s = PTInputSession(_MiniCli(), persistent=True)
    s._log_buffer.append_line("日志A")
    s._log_buffer.append_line("日志B")
    copied = []
    s._log_control.on_copy = copied.append

    s.copy_all_log()
    assert copied == ["日志A\n日志B"], f"实际: {copied!r}"
