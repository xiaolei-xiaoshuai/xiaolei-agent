"""回归守卫 — 拖选高亮样式必须能被 prompt_toolkit 真渲染 (2026-11-08 崩溃事故)。

现场: 全屏 TUI 里**点一下左键**就跳进 prompt_toolkit 的
      `Press ENTER to continue...` 崩溃屏, 之后每次点击都刷一串
      `^[[<32;66;43M` (SGR 鼠标序列被 tty 回显成字面文本)。

根因 (两层, 缺一层都不完整):
  ① `LogControl.create_content` 把高亮样式拼成 `f"{style} sel_hi"` —— 裸词
     `sel_hi` 在 prompt_toolkit 的 style 串里是**颜色值**位置, 渲染时抛
     `ValueError: Wrong color format 'sel_hi'`。`create_content` 在
     `read_from_input` (事件循环 reader 回调) 里被调 → 异常不进 `run_async`,
     而是走 `loop.call_exception_handler` → `Application._handle_exception`
     → `in_terminal()` + `_do_wait_for_enter("Press ENTER to continue...")`。
     必须写成 `class:sel_hi` (类名走 Style 表, 见 `pt_app._style`)。
  ② 上面那条路径**只把 tty 切回 cooked, 不关鼠标上报 (1000h/1006h)** ——
     用户再点鼠标, 终端把 `\\x1b[<b;x;yM` 当普通输入回显成 `^[[<...M`。
     `PTInputSession._install_crash_safety` 在弹提示前先关鼠标,
     `run_persistent` 的 finally 再兜一次 (异常/中断退出路径)。

守卫要点: 断言必须走**真样式解析 / 真渲染**, 只比字符串 "sel_hi" 在不在
里是抓不到这个 bug 的 (当初就是这么漏的)。
"""
import asyncio
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

pytestmark = pytest.mark.tui_bridge_guard


# ── 工具 ───────────────────────────────────────────────────────────────────

def _mouse(y: int, x: int = 0, kind="down"):
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import (
        MouseButton, MouseEvent, MouseEventType,
    )
    et = {
        "down": MouseEventType.MOUSE_DOWN,
        "up": MouseEventType.MOUSE_UP,
        "move": MouseEventType.MOUSE_MOVE,   # 左键按着时的拖拽移动 (保持选区激活)
    }[kind]
    return MouseEvent(position=Point(x=x, y=y), event_type=et,
                      button=MouseButton.LEFT, modifiers=frozenset())


def _ctl_with_lines(n: int = 8, height: int = 20):
    from cli.tui_bridge import LogBuffer, LogControl
    buf = LogBuffer(max_lines=200)
    for i in range(n):
        buf.append_line(f"日志行 {i}")
    ctl = LogControl(buf)
    ctl.create_content(width=80, height=height)
    return ctl, buf


def _select(ctl, y0: int = 2, y1: int = 4):
    ctl.mouse_handler(_mouse(y0, 0, "down"))
    ctl.mouse_handler(_mouse(y1, 5, "up"))


def _select_active(ctl, y0: int = 2, y1: int = 4):
    """拖选到一半 (DOWN → MOVE, **不抬 UP**) 保持选区**激活**态。

    2026-11-28: 高亮现在只在拖选过程中 (左键按着、窗口冻结) 渲染, 复制完 (UP)
    立刻清掉 (不驻留骑在活块行上, 用户现场「字在动、框不动」)。所以要断言
    高亮样式能解析, 得在**抬起前**抓 —— 此时 _sel_active=True、窗口冻结、选区可见。
    """
    ctl.mouse_handler(_mouse(y0, 0, "down"))
    ctl.mouse_handler(_mouse(y1, 5, "move"))


# ── 1. 根因: 高亮段样式必须能被 Style 解析 (裸 `sel_hi` → ValueError) ────────

def test_selection_highlight_style_parses_in_real_style_table():
    """选中行的**内容段**必须带 sel_hi 底色且样式可被真 Style 解析。

    2026-11-28 逐字符高亮后语义变化: 高亮只覆盖**选区内**的可见字符,
    行尾补空格段 (`_pad_line_to`) 与选区外的内容段**不再**带底色 (用户现场
    「黑色贯穿全宽」要修)。所以断言从「每个片段都带底色」(旧整行高亮) 迁移成
    「**至少一个片段**带底色, 且所有片段样式都能被真 Style 解析、无裸 sel_hi
    token」。补空格段空样式是合法的。

    2026-11-28 (第二轮): 高亮现在只在**拖选过程中** (左键按着、窗口冻结) 渲染,
    复制完立刻清掉 (不驻留骑在活块行上)。所以改用 `_select_active` (DOWN→MOVE
    不抬 UP) 抓**激活态**渲染, 而非复制完后的残留。
    """
    from prompt_toolkit.styles import Style

    ctl, _buf = _ctl_with_lines(8)
    _select_active(ctl, 2, 4)
    content = ctl.create_content(width=80, height=20)

    style_table = Style([("sel_hi", "bg:#2a3a5a fg:#ffffff")])
    checked = 0
    for line_no in (2, 3, 4):
        segs = list(content.get_line(line_no))
        assert segs, f"选中行 {line_no} 必须渲染出片段"
        hi_segments = [s for s in segs if "sel_hi" in str(s[0] or "")]
        assert hi_segments, (
            f"选中行 {line_no} 必须有至少一个片段带选中底色 "
            f"(逐字符高亮至少高亮选区内第一个可见字符)")
        for seg in segs:
            style = seg[0]
            # 真解析: 修复前这里抛 ValueError("Wrong color format 'sel_hi'")
            attrs = style_table.get_attrs_for_style_str(style)
            if "sel_hi" in str(style):
                assert attrs.bgcolor in ("2a3a5a", "2a3a5aff"), (
                    f"选中行 {line_no} 的高亮段没带选中底色: {style!r} -> {attrs.bgcolor}")
            checked += 1
    assert checked > 0, "选中行必须有片段"


def test_bare_sel_hi_word_is_not_used_in_style():
    """显式钉死写法: 只能是 `class:sel_hi`, 不能是裸词 `sel_hi`。

    2026-11-28: 高亮只在拖选过程中渲染 → 用 `_select_active` (抬 UP 前) 抓激活态。
    """
    ctl, _buf = _ctl_with_lines(8)
    _select_active(ctl, 2, 4)
    content = ctl.create_content(width=80, height=20)
    for line_no in (2, 3, 4):
        for style, _text in content.get_line(line_no):
            for token in str(style).split():
                assert token != "sel_hi", (
                    "裸 `sel_hi` 会被当成颜色值解析并抛 ValueError, 必须写 class:sel_hi")


def test_unselected_rows_are_not_highlighted():
    ctl, _buf = _ctl_with_lines(8)
    _select_active(ctl, 2, 4)
    content = ctl.create_content(width=80, height=20)
    for line_no in (0, 1, 5, 6):
        for style, _text in content.get_line(line_no):
            assert "sel_hi" not in str(style), (
                f"非选中行 {line_no} 不应带高亮: {style!r}")


# ── 2. 真渲染: 拖选不抛, 选中行带底色 (走 Application 完整渲染链路) ────────

class _FakeCli:
    class _Parser:
        COMMAND_MAP = {"/help": None}
        COMMAND_HELP = {"/help": "show help"}

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


class _CapWriter:
    def __init__(self):
        self.chunks = []

    def write(self, s):
        self.chunks.append(s)

    def flush(self):
        pass


def test_real_render_with_active_selection_does_not_raise():
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    from cli.pt_app import PTInputSession

    s = PTInputSession(_FakeCli(), persistent=True)
    out = Vt100_Output(_CapWriter(), lambda: Size(rows=24, columns=80),
                      term="xterm-256color")
    errors = []
    holder = {}

    async def _run():
        with create_pipe_input() as inp:
            app = s._app
            app.input = inp
            app.output = out
            s._loop = asyncio.get_running_loop()

            def _capture(loop, context):
                errors.append(context)

            app._handle_exception = _capture      # type: ignore[method-assign]
            task = asyncio.create_task(s.run_persistent())
            await asyncio.sleep(0.1)
            for i in range(6):
                s.note(f"log line {i}")
            await asyncio.sleep(0.2)

            # 左键拖选 (DOWN 在第 3 行 → UP 在第 5 行), 触发带选区渲染
            inp.send_text("\x1b[<0;5;3M")
            await asyncio.sleep(0.1)
            inp.send_text("\x1b[<0;5;5m")
            await asyncio.sleep(0.3)

            holder["copied"] = list(_copied)
            s.close()
            task.cancel()
            try:
                await task
            except BaseException:
                pass

    _copied = []
    # 不写真实剪贴板: 挂 on_copy 钩子
    if s._log_control is not None:
        s._log_control.on_copy = _copied.append
    asyncio.run(_run())

    assert errors == [], f"拖选渲染不得在事件循环里抛异常: {errors!r}"
    assert holder.get("copied"), "拖选松手应触发一次复制回调 (整段文本进剪贴板)"


# ── 3. 崩溃兜底: 弹 "Press ENTER to continue" 前必须先关鼠标上报 ─────────────

def test_crash_safety_disables_mouse_before_wait_for_enter(capsys):
    from cli.pt_app import PTInputSession

    s = PTInputSession(_FakeCli(), persistent=True)
    seen = {}

    def _fake_orig(loop, context):
        # 交回 prompt_toolkit 那一刻终端上已经写出的字节
        seen["out_at_orig"] = capsys.readouterr().out

    s._app._handle_exception = _fake_orig
    s._install_crash_safety()          # 包一层: 先关鼠标, 再交回原 handler
    s._app._handle_exception(None, {"message": "boom"})

    at_orig = seen.get("out_at_orig", "")
    assert "\x1b[?1000l" in at_orig, "崩溃前必须关鼠标按钮追踪 (1000l)"
    assert "\x1b[?1006l" in at_orig, "崩溃前必须关 SGR 鼠标编码 (1006l)"


def test_disable_mouse_reporting_bypasses_tui_bridge(monkeypatch):
    """TUI 会话里 sys.stdout 是 TuiStream (会吞控制序列), 必须绕到裸 fd 1。"""
    from cli.pt_app import PTInputSession

    s = PTInputSession(_FakeCli(), persistent=True)
    captured = []
    monkeypatch.setattr("os.write", lambda fd, data: captured.append((fd, data)))

    class _Bridge:
        tui_bridge = True

        def write(self, s):
            raise AssertionError("输出桥会吞控制序列, 关鼠标上报不能走它")

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stdout", _Bridge())
    s._disable_mouse_reporting()

    assert captured, "带 tui_bridge 标记时必须直接写 fd 1"
    fd, data = captured[0]
    assert fd == 1
    assert b"\x1b[?1000l" in data and b"\x1b[?1006l" in data


def test_disable_mouse_reporting_is_idempotent_and_safe(capsys):
    from cli.pt_app import PTInputSession

    s = PTInputSession(_FakeCli(), persistent=True)
    s._disable_mouse_reporting()
    s._disable_mouse_reporting()
    out = capsys.readouterr().out
    assert out.count("\x1b[?1000l") == 2, "每次调用都应写一次关闭序列 (幂等无副作用)"
    assert "\x1b[?1006l" in out
    # 必须把 renderer 的"已开"标记翻回 False, 否则崩溃屏按 ENTER 回来后鼠标永久失效
    assert s._app.renderer._mouse_support_enabled is False


# ── 4. 异常安全外壳: 鼠标/渲染路径"打死也不抛" ─────────────────────────────

def test_mouse_handler_never_raises_into_event_loop(monkeypatch):
    """鼠标回调里的异常必须被外壳吞掉 —— 否则又是一次 Press ENTER 崩溃屏。"""
    from cli.tui_bridge import LogBuffer, LogControl

    buf = LogBuffer(max_lines=20)
    buf.append_line("x")
    ctl = LogControl(buf)

    def _boom(event):
        raise RuntimeError("模拟 provider/切片炸了")

    monkeypatch.setattr(ctl, "_mouse_handler_impl", _boom)
    # 不抛, 且按"未处理"返回 (交回 Window 默认行为)
    assert ctl.mouse_handler(_mouse(0, 0, "down")) is NotImplemented


def test_mouse_handler_survives_copy_failure(monkeypatch):
    """复制链路里任何一环炸 (get_lines_text / pbcopy) 都不许把 TUI 带走。"""
    from cli.tui_bridge import LogBuffer, LogControl

    buf = LogBuffer(max_lines=20)
    for i in range(5):
        buf.append_line(f"行 {i}")
    ctl = LogControl(buf)
    ctl.create_content(width=60, height=10)

    monkeypatch.setattr(buf, "get_lines_text",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("坏缓冲区")))
    assert ctl.mouse_handler(_mouse(1, 0, "down")) is None
    assert ctl.mouse_handler(_mouse(3, 2, "up")) is NotImplemented  # 被外壳兜住


def test_create_content_never_raises(monkeypatch):
    from cli.tui_bridge import LogBuffer, LogControl

    ctl = LogControl(LogBuffer(max_lines=20))

    def _boom(width, height):
        raise ValueError("模拟渲染炸")

    monkeypatch.setattr(ctl, "_create_content_impl", _boom)
    content = ctl.create_content(width=60, height=10)   # 不抛
    assert content.line_count == 0, "渲染失败应退化成空内容, 而不是打死 app"
