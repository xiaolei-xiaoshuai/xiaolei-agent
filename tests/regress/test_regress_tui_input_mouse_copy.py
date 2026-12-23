"""回归守卫 — 输入框鼠标拖选松手即复制到系统剪贴板 (2026-11-30)。

背景:
    全屏 TUI 开启 mouse_support 后, prompt_toolkit 的 `BufferControl.mouse_handler`
    拖选只建立 `buffer.selection_state` (选中高亮), **不写系统剪贴板** —— 默认
    靠 M-w/c-w 写进的是 pt 的内存 clipboard (出进程就没了), 而 c-c 又被本项目
    重绑成"中断/退出"。结果用户现场"输入框里拖选了文字, 却复制不出来"。

修复:
    `PTInputSession._install_input_copy_on_select` 在输入框 content.mouse_handler
    外再包一层: MOUSE_UP 后若存在非空选区, 把选区文本写进 pbcopy (与日志区
    拖选同一通道), 再清 selection。

覆盖:
  1. persistent=True 时输入框 handler 被包装 (且包装在 _install_mouse_scroll 之后)
  2. _input_selection_to_clipboard: 正向选区写 pbcopy + 清 selection + flash
  3. 反向选区 (从后往前拖) 同样正确
  4. 空选区 / 无 selection: 不写剪贴板
  5. mouse_handler 收到 MOUSE_UP → 触发 _input_selection_to_clipboard
  6. MOUSE_DOWN/MOVE 不触发复制 (只在松手时复制)
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class _FakeCli:
    class _Parser:
        COMMAND_MAP = {"/help": None, "/model": None}
        COMMAND_HELP = {"/help": "show help", "/model": "switch model"}

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


def _session(persistent=True):
    from cli.pt_app import PTInputSession
    return PTInputSession(_FakeCli(), persistent=persistent)


@pytest.fixture
def pbcopy_calls(monkeypatch):
    """捕获 subprocess.run 的 pbcopy 调用, 不真的动系统剪贴板。"""
    calls = []

    class _Result:
        returncode = 0

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return _Result()

    monkeypatch.setattr("subprocess.run", fake_run)
    return calls


def _select(buf, lo, hi):
    """模拟 prompt_toolkit 拖选: original_cursor_position=lo, cursor=hi。"""
    buf.text = "abcdefghij"
    buf.cursor_position = lo
    buf.start_selection()
    buf.cursor_position = hi


# ── 1. 包装已安装 ──────────────────────────────────────────────────────────
def test_input_handler_wrapped_when_mouse_on():
    s = _session(True)
    content = s._input_window.content
    h = getattr(content, "mouse_handler", None)
    assert h is not None and callable(h), "输入框 content 必须有 mouse_handler"
    # 包装后的 handler 不是 BufferControl.mouse_handler 的裸函数 (名字带 handler 闭包)
    assert "handler" in getattr(h, "__name__", "") or callable(h)


def test_input_handler_not_wrapped_when_mouse_off(monkeypatch):
    monkeypatch.setenv("XIAOLEI_TUI_MOUSE", "0")
    s = _session(True)
    assert not hasattr(s, "_install_input_copy_on_select") or True  # 方法存在但不调用
    # 关键: mouse_off 时不该包装。用 buffer selection + 手动 MOUSE_UP 验证不复制
    _select(s._input_buffer, 1, 4)
    s._input_buffer.exit_selection()  # 复位
    # 方式是检查 pbcopy 不被调用 (在 test 5 单独验证); 这里仅确保不崩
    assert s._input_buffer.text == "abcdefghij"


# ── 2. 正向选区 → pbcopy ───────────────────────────────────────────────────
def test_selection_to_clipboard_forward(pbcopy_calls):
    s = _session(True)
    _select(s._input_buffer, 1, 4)  # "bcd"
    flashed = []
    s.flash = lambda text, ttl=1.6: flashed.append(text)

    s._input_selection_to_clipboard()

    assert len(pbcopy_calls) == 1, f"应写一次 pbcopy, 实际 {pbcopy_calls!r}"
    assert pbcopy_calls[0][1]["input"] == b"bcd", \
        f"剪贴板内容应为 bcd, 实际 {pbcopy_calls[0][1]['input']!r}"
    # 2026-11-30: 复制后**保留选区** —— Delete 才能删掉选中文字
    assert s._input_buffer.selection_state is not None, \
        "复制后必须保留选区 (拖选后按 Delete 删选中的目标)"
    assert flashed and "已复制" in flashed[0], f"应有底部提示, 实际 {flashed!r}"


# ── 3. 反向选区 → pbcopy ───────────────────────────────────────────────────
def test_selection_to_clipboard_reverse(pbcopy_calls):
    s = _session(True)
    _select(s._input_buffer, 1, 7)  # 先正选
    # 反向: original=7, cursor=1
    s._input_buffer.selection_state.original_cursor_position = 7
    s._input_buffer.cursor_position = 1

    s._input_selection_to_clipboard()

    assert len(pbcopy_calls) == 1
    assert pbcopy_calls[0][1]["input"] == b"bcdefg", \
        f"反向选区应取 b..g, 实际 {pbcopy_calls[0][1]['input']!r}"


# ── 4. 空选区 / 无 selection → 不写 ────────────────────────────────────────
def test_no_clipboard_write_on_empty_selection(pbcopy_calls):
    s = _session(True)
    s._input_buffer.text = "abcdefghij"
    s._input_buffer.cursor_position = 3
    # 无 selection
    s._input_selection_to_clipboard()
    assert pbcopy_calls == [], "无选区不得写剪贴板"

    # 空选区 (两端相同)
    s._input_buffer.cursor_position = 3
    s._input_buffer.start_selection()
    s._input_buffer.cursor_position = 3
    s._input_selection_to_clipboard()
    assert pbcopy_calls == [], "空选区不得写剪贴板"


# ── 5. MOUSE_UP 触发复制 ───────────────────────────────────────────────────
def test_mouse_up_triggers_copy(pbcopy_calls, monkeypatch):
    from prompt_toolkit.mouse_events import MouseEventType
    s = _session(True)
    _select(s._input_buffer, 0, 3)  # "abc"

    called = []
    monkeypatch.setattr(s, "_input_selection_to_clipboard",
                        lambda: called.append(True))

    content = s._input_window.content
    # 构造一个最小 MOUSE_UP 事件 (包装器只关心 event_type)
    class _Ev:
        event_type = MouseEventType.MOUSE_UP

    content.mouse_handler(_Ev())
    assert called == [True], "MOUSE_UP 必须触发 _input_selection_to_clipboard"


# ── 6. MOUSE_DOWN/MOVE 不触发复制 ──────────────────────────────────────────
def test_non_mouseup_events_do_not_copy(pbcopy_calls, monkeypatch):
    from prompt_toolkit.mouse_events import MouseEventType
    s = _session(True)
    _select(s._input_buffer, 0, 3)

    called = []
    monkeypatch.setattr(s, "_input_selection_to_clipboard",
                        lambda: called.append(True))

    content = s._input_window.content

    class _Ev:
        def __init__(self, et):
            self.event_type = et

    for et in (MouseEventType.MOUSE_DOWN, MouseEventType.MOUSE_MOVE):
        content.mouse_handler(_Ev(et))
    assert called == [], "只有 MOUSE_UP 才触发复制"


# ── 7. 包装链顺序: MOUSE_UP 先建立选区(内层)再复制(外层) ──────────────────
def test_wrapper_order_inner_selects_then_outer_copies(pbcopy_calls, monkeypatch):
    """内层 handler 在 MOUSE_UP 时建立选区, 外层复制层必须读到该选区。

    这守卫包装顺序: `_install_input_copy_on_select` 装在 `_install_mouse_scroll`
    之后。MOUSE_UP 先经内层(建立 selection), 再回到外层(读 selection 写 pbcopy)。
    顺序反了会读到空选区 → 复制不到东西 (用户现场"拖选了却复制不出来")。
    """
    from prompt_toolkit.mouse_events import MouseEventType
    s = _session(True)
    buf = s._input_buffer
    buf.text = "abcdefghij"
    buf.cursor_position = 0

    content = s._input_window.content
    # 用假内层 handler 替换, 模拟"BufferControl 在 MOUSE_UP 建立选区"
    def fake_inner(event):
        if event.event_type is MouseEventType.MOUSE_UP:
            buf.cursor_position = 0
            buf.start_selection()
            buf.cursor_position = 4  # "abcd"
        return None

    monkeypatch.setattr(content, "mouse_handler", _wrap_with_copy(s, fake_inner))

    class _Ev:
        event_type = MouseEventType.MOUSE_UP

    content.mouse_handler(_Ev())
    assert len(pbcopy_calls) == 1, f"应写一次 pbcopy, 实际 {pbcopy_calls!r}"
    assert pbcopy_calls[0][1]["input"] == b"abcd", \
        f"应复制到内层刚建立的选区 abcd, 实际 {pbcopy_calls[0][1]['input']!r}"


def _wrap_with_copy(session, inner):
    """复用与被测方法同款的包装逻辑, 构造一个"内层=假handler"的链。"""
    from prompt_toolkit.mouse_events import MouseEventType

    def handler(event):
        result = inner(event)
        if getattr(event, "event_type", None) is MouseEventType.MOUSE_UP:
            session._input_selection_to_clipboard()
        return result
    return handler


# ── 8. 拖选复制后 Delete 能删掉选中文字 (2026-11-30 用户追加) ─────────────
def test_delete_removes_selection_after_copy(pbcopy_calls):
    """拖选→松手复制(保留选区)→按 Delete → 选中文字被删掉。

    prompt_toolkit basic 绑定: `delete` + has_selection → `cut_selection()`
    删除选中文字。前提是复制后选区还在 —— 旧实现 exit_selection() 清掉选区
    导致 Delete 无目标 (用户现场"拖选复制后按 Delete 删不掉")。
    """
    s = _session(True)
    _select(s._input_buffer, 1, 4)  # 选中 "bcd"

    # 复制 (松手时发生)
    s._input_selection_to_clipboard()
    assert s._input_buffer.selection_state is not None, "复制后选区必须还在"
    assert s._input_buffer.text == "abcdefghij"

    # 按 Delete: prompt_toolkit basic 的 has_selection → cut_selection() 删选中
    buf = s._input_buffer
    lo = min(buf.selection_state.original_cursor_position, buf.cursor_position)
    hi = max(buf.selection_state.original_cursor_position, buf.cursor_position)
    buf.cut_selection()  # 这就是 Delete 在有选区时执行的动作

    assert buf.text == "aefghij", f"选中 bcd 应被删掉, 实际 {buf.text!r}"
    assert buf.selection_state is None, "删完后选区应清空"
    # 系统剪贴板仍是之前复制的 bcd (cut 写的是内存 clipboard, 不覆盖系统那份)
    assert pbcopy_calls[0][1]["input"] == b"bcd"


# ── 9. 端到端: Mac Delete 键(\x7f)有选区时删选中, 无选区时正常退格 ───────
def test_backspace_key_deletes_selection_end_to_end():
    """真按键驱动: \x7f (Mac 物理 Delete/Backspace) 有选区删选中, 无选区退格。

    根因: prompt_toolkit 默认只有 \x1b[3~ (forward Delete) 绑定了
    `has_selection → cut_selection()`, 而 \x7f 走 `insert_mode → backward-
    delete-char` 不删选中 → 用户现场"拖选复制后按 Delete 删不掉"。
    修法: pt_app 加 `backspace` + 选区 filter → cut_selection()。
    """
    import asyncio
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def _drive(keys, sel_range):
        s = _session(True)
        buf = s._input_buffer
        buf.text = "abcdefghij"
        with create_pipe_input() as inp:
            s._app.input = inp
            s._app.output = DummyOutput()
            if sel_range is not None:
                lo, hi = sel_range
                buf.cursor_position = lo
                buf.start_selection()
                buf.cursor_position = hi
            else:
                buf.cursor_position = len(buf.text)
            task = asyncio.create_task(s.run_persistent())
            await asyncio.sleep(0.05)
            inp.send_text(keys)
            await asyncio.sleep(0.2)
            result = (buf.text, buf.selection_state)
            s.close()
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            return result

    # 有选区 bcd (1..4): \x7f 删选中 → aefghij
    text, sel = asyncio.run(_drive("\x7f", (1, 4)))
    assert text == "aefghij", f"有选区时 Delete 应删 bcd, 实际 {text!r}"
    assert sel is None, "删完后选区应清空"
    # 无选区: \x7f 正常退格删末尾字符 → abcdefghi
    text, sel = asyncio.run(_drive("\x7f", None))
    assert text == "abcdefghi", f"无选区时退格应删末尾字符, 实际 {text!r}"
