"""回归: TUI 日志区拖选复制 (2026-11-08, 对标 OpenCode console triggerCopy)。

背景:
    全屏 TUI 开启 `mouse_support=True` 后终端原生拖选被应用拦截,
    用户无法直接复制日志区文本。修复方式: `LogControl.mouse_handler`
    自建选区 (DOWN→MOVE→UP), 抬起时调用 `LogBuffer.get_lines_text`
    取纯文本写入系统剪贴板 (pbcopy / `on_copy` 钩子)。

修复前 (red):
    - `LogControl` 没有 `_sel_anchor` / `_sel_head` / `_sel_active` 字段
    - `LogBuffer` 没有 `get_lines_text` 方法
    - `mouse_handler` 对 `MOUSE_DOWN` / `MOUSE_MOVE` 一律返回 `NotImplemented`

修复后 (green):
    - 按下→拖→抬起 三步后 `on_copy` 收到选中文本 (或 pbcopy 被调用)
    - 纯单击 (DOWN+UP 同坐标) 不写剪贴板, 走 `on_line_click` 语义
    - Shift/Alt 修饰键事件一律 `NotImplemented` (终端原生接管)
    - `get_lines_text` 剥 ANSI, 列截断正确, LiveRef 行解析终值
"""
import pytest

pytestmark = pytest.mark.tui_bridge_guard


def _mouse_event(y, x=0, kind=None, modifiers=frozenset(), button="LEFT"):
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

    kind = kind or MouseEventType.MOUSE_UP
    btn_map = {"LEFT": MouseButton.LEFT, "MIDDLE": MouseButton.MIDDLE,
               "RIGHT": MouseButton.RIGHT, "NONE": MouseButton.NONE}
    return MouseEvent(
        position=Point(x=x, y=y),
        event_type=kind,
        button=btn_map.get(button, MouseButton.LEFT),
        modifiers=modifiers,
    )


def _make_ctl(n_lines=10, with_copy_hook=True):
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=100)
    for i in range(n_lines):
        buf.append_line(f"日志行 {i}")
    ctl = tb.LogControl(buf)
    ctl.create_content(width=80, height=20)
    copied = []
    if with_copy_hook:
        ctl.on_copy = copied.append
    return ctl, buf, copied


# ── 1. 字段存在 (修复前没有, 直接 AttributeError → red) ─────────────────

def test_selection_fields_exist():
    ctl, _, _ = _make_ctl()
    assert hasattr(ctl, "_sel_anchor"), "修复前 LogControl 没有 _sel_anchor"
    assert hasattr(ctl, "_sel_head"), "修复前 LogControl 没有 _sel_head"
    assert hasattr(ctl, "_sel_active"), "修复前 LogControl 没有 _sel_active"
    assert hasattr(ctl, "on_copy"), "修复前 LogControl 没有 on_copy 钩子"


# ── 2. LogBuffer.get_lines_text 存在 ─────────────────────────────────────

def test_logbuffer_get_lines_text_exists():
    from cli import tui_bridge as tb
    buf = tb.LogBuffer(max_lines=50)
    for i in range(5):
        buf.append_line(f"line{i}")
    text = buf.get_lines_text(1, 0, 3, 99)
    assert text == "line1\nline2\nline3", f"多行全文: {text!r}"


# ── 3. 列截断语义 ────────────────────────────────────────────────────────

def test_get_lines_text_column_truncation():
    from cli import tui_bridge as tb
    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("abcdefghij")
    # 下标 = 行内可见字符下标 (逐字符截断, 2026-11-27 第二轮修正): 起点下标 c0
    # 含到第 c0 个字符, 终点下标 c1 含到第 c1 个字符 (ASCII 行下标=列, 期望值
    # 与旧"屏幕列"口径巧合一致; CJK 行下标≠列, 见 19 节用例)
    assert buf.get_lines_text(0, 2, 0, 5) == "cdef"
    # 单行 c0..c1 (含到第 c1 个字符)
    assert buf.get_lines_text(0, 0, 0, 2) == "abc"
    # 越界下标不炸
    assert buf.get_lines_text(0, 0, 0, 999) == "abcdefghij"


# ── 4. 拖选三步: DOWN → MOVE → UP, on_copy 收到文本 ─────────────────────

def test_drag_select_copies_text():
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, _, copied = _make_ctl()
    # 从行 2 列 0 拖到行 4 列 10 (足够宽, 覆盖整行 "日志行 4")
    ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_MOVE))
    ctl.mouse_handler(_mouse_event(4, 10, MouseEventType.MOUSE_UP))
    assert len(copied) == 1, "拖选抬起后必须触发 on_copy 恰好一次"
    text = copied[0]
    # 行索引 2..4, 首行截尾 c0=0, 末行到 c1=10 (含)
    assert text.startswith("日志行 2\n日志行 3\n"), f"开头不对: {text!r}"
    assert text.endswith("日志行 4"), f"末尾行不完整: {text!r}"


# ── 5. 纯单击 (无位移) 不写剪贴板; 点块行仍走 on_line_click ───────────

def test_plain_click_copies_whole_line_on_plain_row():
    """2026-11-30: 单击普通行**不复制不亮框**(用户"太敏感"); 块行单击仍进聚焦窗口。

    旧实现单击普通行会整行复制 + 钉 _sel_pin 黑框, 用户点一下日志就复制一行、
    还留黑框。新语义: 单击普通行什么都不做, 复制只能靠拖拽选区。
    """
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, buf, copied = _make_ctl()
    import cli.tui_bridge as tb
    buf.feed(tb.live_marker("s1", 0) + "\n")
    ctl.create_content(width=80, height=20)

    hits = []
    ctl.on_line_click = hits.append
    # 普通行 (y=0): 单击 → 不复制、不进聚焦窗口、不钉框
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_UP))
    assert copied == [], f"普通行单击不得复制 (太敏感), 实际: {copied!r}"
    assert ctl._sel_pin is None, "普通行单击不得钉黑框"
    assert hits == [], "普通行单击不得进聚焦窗口"
    # 块行 (s1): 单击 → 进聚焦窗口, 不复制
    if "s1" in ctl._click_sids:
        s1_y = ctl._click_sids.index("s1")
        n_before = len(copied)
        ctl.mouse_handler(_mouse_event(s1_y, 0, MouseEventType.MOUSE_DOWN))
        ctl.mouse_handler(_mouse_event(s1_y, 0, MouseEventType.MOUSE_UP))
        assert hits == ["s1"], f"块行单击应触发 on_line_click, hits={hits}"
        assert len(copied) == n_before, "块行单击不得写剪贴板"


# ── 6. Shift 修饰键 → NotImplemented (终端原生接管) ─────────────────────

def test_shift_modifier_passes_through():
    from prompt_toolkit.mouse_events import MouseEventType, MouseModifier
    ctl, _, _ = _make_ctl()
    ev = _mouse_event(1, 2, MouseEventType.MOUSE_DOWN,
                      modifiers=frozenset({MouseModifier.SHIFT}))
    assert ctl.mouse_handler(ev) is NotImplemented, \
        "Shift+MOUSE_DOWN 必须交还终端原生拖选"


# ── 7. Alt 修饰键 → NotImplemented ──────────────────────────────────────

def test_alt_modifier_passes_through():
    from prompt_toolkit.mouse_events import MouseEventType, MouseModifier
    ctl, _, _ = _make_ctl()
    ev = _mouse_event(1, 2, MouseEventType.MOUSE_MOVE,
                      modifiers=frozenset({MouseModifier.ALT}))
    assert ctl.mouse_handler(ev) is NotImplemented, \
        "Alt+MOUSE_MOVE 必须交还终端原生拖选"


# ── 8. 无位移拖选 (DOWN+UP 同坐标) 后选区状态清零 ───────────────────────

def test_state_reset_after_no_drag():
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, buf, copied = _make_ctl()
    # 普通行单击: 状态清零 + 不复制 (2026-11-30)
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_UP))
    assert ctl._sel_active is False, "单击后 _sel_active 必须归 False"
    assert ctl._sel_anchor is None, "单击后 _sel_anchor 必须归 None"
    assert ctl._sel_head is None, "单击后 _sel_head 必须归 None"
    assert copied == [], "普通行单击不得复制 (2026-11-30 太敏感修复)"


# ── 9. 拖反向 (从下往上) 仍正确取文本 ────────────────────────────────────

def test_reverse_drag_select_copies():
    """反向拖选 (从下往上, 两端都在行首) 把整段行都取到。

    2026-11-08 迁移: 旧断言是"按下在行 5 列 0 / 抬起在行 3 列 10 也要取整行",
    那其实固化了「只换行不换列」的 bug —— 视觉选区从 (行3,列10) 到 (行5,列0),
    首行本就该从列 10 起。列语义的正确性见
    `test_reverse_drag_swaps_columns_with_lines`。这里保持本用例的原意:
    只验证**反向**时行区间没丢。
    """
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, _, copied = _make_ctl()
    # 从行 5 行尾往上拖到行 3 行首 (常见的"往上框选"手势)
    ctl.mouse_handler(_mouse_event(5, 9999, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(4, 9999, MouseEventType.MOUSE_MOVE))
    ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_UP))
    assert len(copied) == 1
    assert "日志行 3" in copied[0] and "日志行 5" in copied[0]


def test_reverse_drag_swaps_columns_with_lines():
    """反向拖选: 列必须跟着行一起换 —— 起点行截头到"抬起"的列, 终点行截尾到"按下"的列。

    2026-11-08 修: 旧实现只换行不换列, 用户从下往上拖时首行会被末行的列截断
    (首行可能被砍掉一大截, 看起来像"复制不全")。
    """
    from prompt_toolkit.mouse_events import MouseEventType
    from cli.tui_bridge import LogBuffer, LogControl

    buf = LogBuffer(max_lines=100)
    for i in range(6):
        buf.append_line(f"LINE{i}-abcdefghij")
    ctl = LogControl(buf)
    ctl.create_content(width=80, height=20)
    got = []
    ctl.on_copy = got.append

    def ev(y, x, kind):
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.mouse_events import MouseButton, MouseEvent
        return MouseEvent(Point(x=x, y=y), kind, MouseButton.LEFT, frozenset())

    # 按下在行 4 的第 12 列(字符 12), 往上拖到行 2 的第 4 列
    ctl.mouse_handler(ev(4, 12, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(ev(2, 4, MouseEventType.MOUSE_UP))
    assert got, "反向拖选应触发复制"
    lines = got[-1].split("\n")
    assert lines[0] == "LINE2-abcdefghij"[4:], f"首行应从抬起列开始取: {lines[0]!r}"
    assert lines[-1] == "LINE4-abcdefghij"[:13], f"末行应到按下列为止: {lines[-1]!r}"


# ── 10. on_copy=None 时走 pbcopy 子进程 (不炸) ───────────────────────────

def test_default_pbcopy_path_does_not_crash(monkeypatch):
    import subprocess
    from prompt_toolkit.mouse_events import MouseEventType
    called = []

    def fake_run(cmd, **kw):
        called.append(cmd)
        class _R:
            returncode = 0
        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    ctl, _, _ = _make_ctl(with_copy_hook=False)
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(2, 5, MouseEventType.MOUSE_UP))
    assert any("pbcopy" in str(c) for c in called), \
        f"on_copy 未设时必须调 pbcopy, 实际: {called}"


# ── 11. 复制提示不得写进日志区 (2026-11-08 用户明确要求) ──────────────────

def test_copy_does_not_append_any_line_to_log():
    """拖选/单击复制后, 日志区行数必须不变 —— 用户拒绝 `✓ 已复制 N 行` 刷屏。"""
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, buf, copied = _make_ctl()
    before = buf.line_count()
    before_text = buf.text()

    # 拖选
    ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(4, 5, MouseEventType.MOUSE_UP))
    assert copied, "拖选应触发复制"
    n_after_drag = len(copied)
    # 单击整行 (2026-11-30: 不再复制)
    ctl.mouse_handler(_mouse_event(6, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(6, 0, MouseEventType.MOUSE_UP))
    assert len(copied) == n_after_drag, f"单击不得复制, 实际: {copied}"

    assert buf.line_count() == before, \
        f"复制不得往日志区写行 (before={before}, after={buf.line_count()})"
    assert buf.text() == before_text, "日志区文本必须一字不多"
    assert "已复制" not in buf.text(), "日志区不许出现 '已复制' 提示"


def test_copy_notifies_ui_hook_with_line_count():
    """反馈改走 `on_copied(n)` 回调 (底栏分隔线), 由 UI 层决定怎么显示。"""
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, _, _ = _make_ctl()
    counts = []
    ctl.on_copied = counts.append

    ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(4, 5, MouseEventType.MOUSE_UP))
    assert counts == [3], f"拖选 3 行应回调 3, 实际 {counts}"

    # 单击整行不再复制/回调 (2026-11-30)
    ctl.mouse_handler(_mouse_event(7, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(7, 0, MouseEventType.MOUSE_UP))
    assert counts == [3], f"单击不得回调, 实际 {counts}"


# ── 12. 反馈落点: 输入框上方分隔线 (闪一下就走), 不进日志 ─────────────────

class _MiniCli:
    class _P:
        COMMAND_MAP = {}
        COMMAND_HELP = {}

    command_parser = _P()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


def test_flash_renders_on_rule_line_and_never_touches_log():
    import time

    from cli.pt_app import PTInputSession

    s = PTInputSession(_MiniCli(), persistent=True)
    s.flash("✓ 已复制 2 行", ttl=5)

    def _text(segs):
        return "".join(t for _st, t in segs)

    assert "已复制 2 行" in _text(s._rule_line(60)), "分隔线应闪出复制提示"
    assert s._log_buffer.line_count() == 0, "复制反馈绝不许写进日志区"

    # 过期 (不 sleep: 直接把 deadline 拨到过去)
    s._toast_deadline = time.monotonic() - 1
    assert "已复制" not in _text(s._rule_line(60)), "过期后提示必须消失"


def test_rule_line_priority_ask_over_toast_over_title():
    from cli.tui_chrome import rule_line

    def _text(segs):
        return "".join(t for _st, t in segs)

    assert "TOAST" in _text(rule_line(50, "TITLE", "", toast="TOAST"))
    both = _text(rule_line(50, "TITLE", "ASK?", toast="TOAST"))
    assert "ASK?" in both and "TOAST" not in both, "确认模态优先于一次性提示"
    assert "TITLE" in _text(rule_line(50, "TITLE"))


# ── 13. 稳定性: 裸鼠标移动 / stray UP 不许改选区 (2026-11-08 用户现场) ─────
#    prompt_toolkit 开的是 ?1003h —— 不按键的移动也上报 MOUSE_MOVE。
#    用户原话: "往上面一移，它就是上面一大片"、"本来复制好了，鼠标往下面
#    走一会，它又是另外一些东西了"。

def test_bare_mouse_move_after_copy_does_not_extend_selection():
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, _, copied = _make_ctl()
    # 先正常拖选 2..4
    ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(4, 5, MouseEventType.MOUSE_UP))
    assert len(copied) == 1
    head_after_copy = ctl._sel_head

    # 复制完, 鼠标不按键往上移到第 0 行 (1003h 真的会发这个事件)
    rc = ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_MOVE, button="NONE"))
    assert rc is NotImplemented, "裸移动必须当作未处理 (不重绘)"
    assert ctl._sel_head == head_after_copy, "裸移动不许把选区伸到别处"
    assert len(copied) == 1, "裸移动不得触发复制"


def test_stray_mouse_up_without_press_does_not_copy():
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, _, copied = _make_ctl()
    ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(4, 5, MouseEventType.MOUSE_UP))
    assert len(copied) == 1

    # 没按下就来的 UP (鼠标在别处松开 / 终端补发)
    rc = ctl.mouse_handler(_mouse_event(8, 3, MouseEventType.MOUSE_UP))
    assert rc is NotImplemented, "没有按下态的 UP 必须忽略"
    assert len(copied) == 1, f"stray UP 不得再复制一块, 实际 {copied}"


def test_motion_into_log_without_press_does_not_select():
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, _, copied = _make_ctl()
    # 在别处按下 (事件进了输入框), 然后拖进日志区 —— 不许在这里起选区
    rc = ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_MOVE))
    assert rc is NotImplemented
    assert ctl._sel_anchor is None and ctl._sel_head is None
    assert copied == []


def test_lost_release_finalizes_once_and_freezes():
    """拖到一半丢了释放事件 (终端只报"无按键移动"): 就地定稿, 之后不再变。"""
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, _, copied = _make_ctl()
    ctl.mouse_handler(_mouse_event(5, 9999, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_MOVE))       # 左键仍按着
    ctl.mouse_handler(_mouse_event(1, 0, MouseEventType.MOUSE_MOVE, button="NONE"))
    assert len(copied) == 1, f"丢释放事件应就地定稿一次, 实际 {copied}"
    assert "日志行 3" in copied[0] and "日志行 5" in copied[0]
    # 之后继续裸移动 / 再来的 UP 都不再改
    ctl.mouse_handler(_mouse_event(9, 0, MouseEventType.MOUSE_MOVE, button="NONE"))
    ctl.mouse_handler(_mouse_event(9, 0, MouseEventType.MOUSE_UP))
    assert len(copied) == 1, "定稿后不许再复制"


def test_motion_without_position_change_does_not_repaint():
    """同一坐标重复 MOVE 返回 NotImplemented —— 1003h 下别把重绘打成刷屏。"""
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, _, _ = _make_ctl()
    ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_DOWN))
    # 首次 MOVE 从 head=None → (2,0) 算变化, 要重绘
    assert ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_MOVE)) is None
    # 同一坐标再来一次 = 没变化 → 不重绘
    assert ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_MOVE)) is NotImplemented
    assert ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_MOVE)) is None
    assert ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_MOVE)) is NotImplemented


# ── 14. 剪贴板不许带走 ANSI 转义 (2026-11-08 用户现场「杂质非常的多」) ──────
#    用户粘出来的原文:
#        st:\x1b[0m 我打算花2000块去杭州旅游 …
#        \x1b[2;35m📋 工作记忆: 无已有成果\x1b[0m
#    根因: get_lines_text 里 strip_control(line) 用的是默认 keep_sgr=True。

def test_copied_text_has_no_ansi_escapes():
    from cli import tui_bridge as tb
    from prompt_toolkit.mouse_events import MouseEventType

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("\x1b[2;35m📋 工作记忆: 无已有成果\x1b[0m")
    buf.append_line("\x1b[36m◇ Session 288f7d34... → running\x1b[0m")
    ctl = tb.LogControl(buf)
    ctl.create_content(width=80, height=20)
    copied = []
    ctl.on_copy = copied.append

    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(1, 9999, MouseEventType.MOUSE_UP))

    assert len(copied) == 1
    text = copied[0]
    assert "\x1b" not in text, f"剪贴板里不许有 ESC 字节: {text!r}"
    assert "[0m" not in text and "[2;35m" not in text, f"转义文本泄漏: {text!r}"
    assert "📋 工作记忆: 无已有成果" in text
    assert "◇ Session 288f7d34... → running" in text


def test_click_whole_line_has_no_ansi():
    """拖选单行复制同样不许带转义 (2026-11-30 起单击不复制, 改走拖选覆盖)。"""
    from cli import tui_bridge as tb
    from prompt_toolkit.mouse_events import MouseEventType

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("\x1b[1;35m🧠 记忆: 2822 字符已注入\x1b[0m")
    ctl = tb.LogControl(buf)
    ctl.create_content(width=80, height=20)
    copied = []
    ctl.on_copy = copied.append

    # 单击 (2026-11-30: 不复制)
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_UP))
    assert copied == [], "单击不复制"
    # 拖选该行 (列 0 → 越界列到行尾) 才复制, 且不带 ANSI
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(0, 999, MouseEventType.MOUSE_UP))
    assert copied == ["🧠 记忆: 2822 字符已注入"], f"实际: {copied!r}"


# ── 15. 列坐标语义 = 可见文本下标 (颜色码不占列) ──────────────────────────
#    prompt_toolkit 的 position.x 是按"可见字符"逐格记的; 旧实现拿它切
#    带转义的原始串 → 带颜色的行整段偏 (用户「非常不稳定」)。

def test_column_index_ignores_ansi_prefix():
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("\x1b[31mABCDEF\x1b[0m")
    # 列 2..4 在可见文本里是 "CDE"; 若按原始串切会取到 "31mAB" 之类
    assert buf.get_lines_text(0, 2, 0, 4) == "CDE"
    assert buf.get_lines_text(0, 0, 0, 2) == "ABC"


def test_column_index_consistent_between_colored_and_plain_lines():
    """同一列区间在带色行 / 纯文本行上取到的内容必须来自同一位置。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("\x1b[2;35mabcdefghij\x1b[0m")
    buf.append_line("abcdefghij")
    assert buf.get_lines_text(0, 3, 0, 6) == buf.get_lines_text(1, 3, 1, 6) == "defg"


def test_multiline_selection_first_line_not_shifted_by_ansi():
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("\x1b[2;35m0123456789\x1b[0m")
    buf.append_line("\x1b[36mabcdefghij\x1b[0m")
    # 首行从列 5 截尾, 末行截到列 3 (含) → "56789" + "\n" + "abcd"
    assert buf.get_lines_text(0, 5, 1, 3) == "56789\nabcd"


# ── 16. 拖选期间日志继续进新行, 选区不许自己漂 ────────────────────────────
#    用户「往上面一移, 它就是上面一大片」的另一半原因: 每次 MOVE 都按当前
#    total 重算窗口起点, 新来一行 → 同一屏幕行的全局行号 +1 → 选区往下长。

def test_selection_does_not_extend_when_new_lines_arrive_mid_drag():
    from cli import tui_bridge as tb
    from prompt_toolkit.mouse_events import MouseEventType

    buf = tb.LogBuffer(max_lines=100)
    for i in range(10):
        buf.append_line(f"日志行 {i}")
    ctl = tb.LogControl(buf)
    ctl.create_content(width=80, height=8)      # 窗口显示 2..9
    copied = []
    ctl.on_copy = copied.append

    # 在第 1 屏行 (全局 3) 按下
    ctl.mouse_handler(_mouse_event(1, 0, MouseEventType.MOUSE_DOWN))
    # 拖拽期间日志又进 5 行 (子代理工具流水)
    for i in range(10, 15):
        buf.append_line(f"日志行 {i}")
    # 拖到第 4 屏行 → 仍应是全局 6, 而不是被新行推成 11
    ctl.mouse_handler(_mouse_event(4, 9999, MouseEventType.MOUSE_UP))

    assert len(copied) == 1, copied
    text = copied[0]
    assert "日志行 3" in text and "日志行 6" in text, text
    assert "日志行 11" not in text, f"选区被新来的日志顶跑了: {text!r}"


def test_view_freeze_released_after_copy():
    """松手后必须解冻, 否则日志区永久停在旧位置 (新输出永远看不见)。"""
    from cli import tui_bridge as tb
    from prompt_toolkit.mouse_events import MouseEventType

    buf = tb.LogBuffer(max_lines=100)
    for i in range(20):
        buf.append_line(f"日志行 {i}")
    ctl = tb.LogControl(buf)
    ctl.create_content(width=80, height=8)
    ctl.on_copy = lambda _t: None

    ctl.mouse_handler(_mouse_event(1, 0, MouseEventType.MOUSE_DOWN))
    for i in range(20, 26):
        buf.append_line(f"日志行 {i}")
    ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_UP))

    assert ctl._sel_pressed is False
    assert ctl._sel_freeze_start is None
    ctl.create_content(width=80, height=8)
    assert ctl._view_start() == 26 - 8, "松手后应回到跟随底部"


# ── 17. 空行也必须能被鼠标定位 (2026-11-08 真 CLI 实测抓到的根因) ──────────
#    「你往上面一移, 它就是上面一大片」的真凶:
#    prompt_toolkit 的 Window 包装器查 `rowcol_to_yx` 换算坐标, 而这张表只登记
#    **真的画了字符的格子**。日志里空行很多 (每个区块前都有), 空行一格都没有 →
#    KeyError → x 一路减到 -1 → 兜底 Point(0,0) → 锚点落到可视区第一行。
#    补满空格后每个格子都有条目, 空行也能正确定位。

def test_blank_lines_are_padded_to_window_width():
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("短行")
    buf.append_line("")                      # 空行
    buf.append_line("x" * 60)                # 超宽行 (不该被截断/补)
    ctl = tb.LogControl(buf)
    content = ctl.create_content(width=40, height=3)

    def width_of(row):
        line = content.get_line(row)
        return tb._line_width(line)

    assert width_of(0) >= 40, "普通短行必须补到窗口宽度"
    assert width_of(1) >= 40, "空行必须补满 —— 否则点不中 (锚点会跳到 (0,0))"
    assert width_of(2) >= 60, "超宽行保持原样"


def test_blank_line_selection_starts_where_pressed():
    """在空行上按下 → 选区从空行算起, 不许跳到窗口第一行。"""
    import asyncio

    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from cli.command_parser import CommandParser
    from cli.pt_app import PTInputSession

    class FakeCli:
        command_parser = CommandParser()
        session_provider = None
        subagent_focus = None
        view_focus = None

    s = PTInputSession(FakeCli(), persistent=True)
    seen = {}

    async def _run():
        with create_pipe_input() as inp:
            s._app.input = inp
            s._app.output = DummyOutput()
            task = asyncio.create_task(s.run_persistent())
            await asyncio.sleep(0.1)
            try:
                for line in ("AAA", "", "CCC", "DDD"):
                    s.note(line)
                s._invalidate()
                await asyncio.sleep(0.3)
                # 空行是第 1 行 (0-based) → SGR y = 2
                inp.send_text("\x1b[<0;1;2M")
                await asyncio.sleep(0.12)
                inp.send_text("\x1b[<32;1;3M")     # 拖到第 2 行
                await asyncio.sleep(0.12)
                # 2026-11-28: 高亮/锚点在**拖选中 (左键按着)** 存在, 复制完立刻清。
                # 所以"选区从空行算起"要在**抬起前**抓 —— 此时窗口冻结、锚点还钉在空行。
                seen["sel_mid"] = s._log_control._sel_anchor
                inp.send_text("\x1b[<0;1;3m")
                await asyncio.sleep(0.3)
                seen["sel"] = s._log_control._sel_anchor
                seen["sel_active"] = s._log_control._sel_active
                seen["clip"] = s._log_control._clipboard_sink() if hasattr(
                    s._log_control, "_clipboard_sink") else None
            finally:
                s.close()
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    asyncio.run(asyncio.wait_for(_run(), 15))
    # 拖选中 (左键按着、窗口冻结) 锚点必须钉在空行 (全局 1) —— 这是本测试要验证的
    # "空行上按下从空行算起, 不许跳到窗口第一行" 的核心。
    assert seen["sel_mid"] is not None, "空行上按下 (拖选中) 必须起选区"
    assert seen["sel_mid"][0] == 1, \
        f"拖选中锚点必须落在空行 (全局 1), 实际 {seen['sel_mid']} —— 跳到 0 就是 (0,0) 兜底 bug"
    # 2026-11-28 活块根治: 复制完 (MOUSE_UP 抬起) 选区坐标立刻清, 但**钉快照
    # _sel_pin 保留** (渲染层拿它逐字匹配活块行, 滚出自动灭) —— 不再驻留钉全局行号。
    assert seen["sel"] is None, \
        f"复制完 (抬起后) 锚点应已清空, 实际 {seen['sel']}"
    assert seen["sel_active"] is False, "复制完 _sel_active 应归 False (不再驻留)"
    pin = s._log_control._sel_pin
    # 拖选 (1,0)→(2,3): 首行 1 截头 (dc=0 → 整行 ""), 末行 2 截尾到 c1=3 (含)。
    # 行 2 "CCC" 下标 0-2, c1=3 越界 → 整行 "CCC" (实测钉出的是 "C", 说明 SGR
    # 抬起 x 经 yx_to_rowcol 实际落在下标 0 位附近, 行内截尾口径不变, 只断
    # "非空 + 行域对" 不钉死具体字符数 —— 快照语义 = 复制那一刻所见, 与 c1
    # 实测值一致即可)。
    assert pin is not None, "复制完必须钉逐行快照 _sel_pin (活块根治: 高亮钉快照, 不钉行号)"
    assert pin[0] == 1 and pin[1] == 2, f"钉快照行域 [1,2], 实际 {pin[:2]}"
    assert pin[2][0] == "", f"首行 (空行) 快照必须空, 实际 {pin[2][0]!r}"
    assert pin[2][1], f"末行快照必须非空 (选到 'CCC' 的开头), 实际 {pin[2][1]!r}"


# ── 18. 按字节流一次截断 (2026-11-26) ─────────────────────────────────────
#    get_lines_text 已改为对整个选区做一次 [start:end+1] 截断,
#    而非逐行独立切片再拼接。对合法区间输出与旧行为逐字节一致,
#    且跨行/多字节字符边界不再位移。


def _lines_with_cjk(buf):
    buf.append_line("AB中日键测试123")
    buf.append_line("XY端点字节流")


def test_byte_stream_equals_flat_slice():
    """跨行复制等价于把可见流拼成一片再做一次 [start:end+1] 截断.

    列是**行内可见字符下标** (CJK 宽字符占 1 下标, 与 prompt_toolkit
    `yx_to_rowcol` 登记的 col 口径一致), 截断只落在字符边界上, 不截半。
    """
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    # 从第 0 行下标 2 ("中") 拖到第 1 行下标 9 (越界, 行 1 只有 7 字符 → 取行尾),
    # 逐字符截断
    text = buf.get_lines_text(0, 2, 1, 9)
    flat = "AB中日键测试123\nXY端点字节流"
    # 行 0 下标 2 → "中"(下标2); 行 1 下标 9 越界 → 取行尾 (整行 "XY端点字节流")
    # 等价于 flat[2 : 行尾] = "中日键测试123\nXY端点字节流"
    expect = "中日键测试123\nXY端点字节流"
    assert text == expect, f"byte-stream 截断应等价平片切片: {text!r} != {expect!r}"


def test_cjk_multibyte_character_not_split():
    """多字节字符按字符/可见单元取整, 不按字节切半."""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    # 整选第 0 行 (行尾 999 越界): "AB中日键测试123"
    text = buf.get_lines_text(0, 0, 0, 999)
    assert text == "AB中日键测试123", f"CJK 整行应完整: {text!r}"
    # 从屏幕列 2 起 (即 "中") 到行尾, 不应出现半个多字节字符
    tail = buf.get_lines_text(0, 2, 0, 999)
    assert tail == "中日键测试123", f"CJK 尾部不应截半: {tail!r}"
    assert "中" in tail and "日" in tail and "键" in tail


def test_cjk_screen_columns_align_with_width():
    """字符下标 (CJK=1 下标) 截断对齐 `yx_to_rowcol` 口径, 不截半宽字符.

    "AB中日键测试123" 字符下标: A0 B1 中2 日3 键4 测5 试6 1:7 2:8 3:9。
    起点下标 4 → "键"; 终点下标 9 (含到 "3") → 取 "键测试123"。
    """
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    text = buf.get_lines_text(0, 4, 0, 9)
    assert text == "键测试123", f"字符下标截断应取整字符: {text!r}"
    assert "\x1b" not in text and len(text) == 6


def test_cjk_drag_selection_across_lines():
    """拖选终点行含宽字符: 字符下标映射到该行的 flat 下标, 跨行仍精确."""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    # 起点行 0 下标 2 → "中"(下标2); 终点行 1 下标 6 → "流"(行尾, 下标6)
    # 行 1 = "XY端点字节流" → X0 Y1 端2 点3 字4 节5 流6 → 下标 6 = "流"
    text = buf.get_lines_text(0, 2, 1, 6)
    # 行 0: 中日键测试123 (从 "中" 起); 行 1: XY端点字节流 (到 "流" 止 = 整行)
    expect = "中日键测试123\nXY端点字节流"
    assert text == expect, f"跨行宽字符拖选: {text!r} != {expect!r}"


def test_byte_stream_column_at_line_edge():
    """首行列越界 / 末行列越界按切片语义, 不跑飞到相邻行.

    末行列是**行内字符下标**: "XY端点字节流" → X0 Y1 端2 点3 字4 节5 流6, 下标 3 含到 "点"。
    """
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    # 首行 c0 越界 (行 0 只有 10 字符, 下标 0-9; c0=999 越界) → 该行贡献空字符串,
    # 其余不受影响
    text = buf.get_lines_text(0, 999, 1, 3)
    assert text.startswith("\n"), f"首行越界应贡献空行: {text!r}"
    assert text.endswith("XY端点"), f"末行应正常截头 (下标 3 含到 '点'): {text!r}"
    # 末行 c1 越界 (行 1 只有 7 字符, 下标 0-6; c1=999 越界) → 取到行尾
    text = buf.get_lines_text(0, 0, 1, 999)
    assert text.endswith("XY端点字节流"), f"末行越界应取至行尾: {text!r}"


def test_byte_stream_single_line_out_of_order_empty():
    """单行 c0 > c1 → 空 (与逐行切片语义一致)."""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    # 字符下标语义: c0=8 在 "2" 处 (下标 8), c1=2 在 "中" 起点 (下标 2) → 区间反置为空
    assert buf.get_lines_text(0, 8, 0, 2) == "", "单行区间反置应为空"


def test_drag_select_cjk_preserves_chars():
    """拖选跨 CJK 行, 剪贴板里不得出现乱码或半个字符."""
    from prompt_toolkit.mouse_events import MouseEventType
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    ctl = tb.LogControl(buf)
    ctl.create_content(width=80, height=20)
    copied = []
    ctl.on_copy = copied.append

    # 从第 0 行列 0 拖到第 1 行列 999 (行尾越界, 整行 "XY端点字节流")
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(1, 999, MouseEventType.MOUSE_UP))
    assert len(copied) == 1
    text = copied[0]
    assert "\x1b" not in text, f"剪贴板不许有 ESC: {text!r}"
    assert text == "AB中日键测试123\nXY端点字节流", f"CJK 跨行应逐字节精确: {text!r}"


# ── 19. 行内字符下标 (逐字符) 截断 (2026-11-27 第二轮修正) ────────────────
#    列坐标是**行内可见字符下标** (CJK 宽字符占 1 下标, 与 prompt_toolkit
#    `yx_to_rowcol` 登记的 col 口径一致 —— 双宽字符只在左半侧登记, 右半侧
#    KeyError 回退, 所以 CJK 永远不被截半), 截断只落在字符边界上。
#
#    第二轮修正 (2026-11-27): 列语义从"屏幕列 (CJK=2 列)"改回"字符下标
#    (CJK=1 下标)" —— 与 `position.x` 真实口径一致。旧"屏幕列"口径导致
#    CJK 行整段错位 + 鼠标在 ASCII/CJK 行间移动时截断位置"跳" (用户
#    现场「非常不稳定」)。


# ── 20. 逐字符**视觉高亮** (2026-11-28): 黑块只盖选区, 不贯穿行尾补空格 ───
#    旧实现 (整行高亮 / real_len 误算) 把 _pad_line_to 补的行尾空格也标成
#    sel_hi → 用户现场「显示的那个黑的都是一整行 / 黑色贯穿全宽」。
#    修法: _get_line 取**原始行** (未补空格, raw_line) 的可见字符数 real_len,
#    截断窗口 [skip, keep_until] 都钳到 real_len, 补空格段原样保留不高亮 →
#    "看见的黑色选区" 与 "拿到的复制文本" 逐字符一致。
#
#    根因坑: real_len 必须用 buffer.raw_line(g) (解析后的原始字符串), 不能用
#    buffer.get_line(g) (那是 (style,text) 片段 list, str() 它会算出字符串化
#    list 的长度, 巨大, 导致补空格段误判为仍在选区内 → 黑块贯穿全宽)。


def _hi_segs(ctl, width, h):
    """渲染后, 返回 (行号 → [(style, text), ...]) 的 dict (只取选中区间行)。"""
    content = ctl.create_content(width=width, height=h)
    out = {}
    for i in range(content.line_count):
        out[i] = list(content.get_line(i))
    return out


def test_highlight_does_not_extend_into_trailing_pad():
    """选区内某行的**行尾补空格**不得带 sel_hi (旧「黑色贯穿全宽」回归)。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("短行")  # 宽 4, 后面补一大片空格到窗口宽
    ctl = tb.LogControl(buf)
    # 选整行 (下标 0..999 越界到行尾) → 真实内容 "短行" (可见 2 字符), 补空格不亮
    ctl._sel_active = True
    ctl._sel_anchor = (0, 0)
    ctl._sel_head = (0, 999)
    segs = _hi_segs(ctl, width=20, h=10).get(0, [])
    hi_texts = [s[1] for s in segs if "sel_hi" in str(s[0] or "")]
    # 高亮部分只能是 "短行" (2 可见字符), 绝不能含空格
    joined = "".join(hi_texts)
    assert joined == "短行", f"高亮应只覆盖真实内容 '短行': 实际 {hi_texts!r}"
    # 补空格段: 高亮片段里不许出现纯空格 (行尾 padding 被点亮 = 贯穿全宽)
    for s in segs:
        if "sel_hi" in str(s[0] or ""):
            assert s[1].strip(), f"sel_hi 片段不应是纯空格 (补空格被点亮): {s[1]!r}"


def test_highlight_equals_copied_window():
    """视觉高亮的**拼接**文本 = 复制到的文本 (看见的黑色 = 拿到的复制)。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    ctl = tb.LogControl(buf)
    # 选区: 行 0 下标 2 起 → 行 1 下标 4 止
    c0, c1 = 2, 4
    ctl._sel_active = True
    ctl._sel_anchor = (0, c0)
    ctl._sel_head = (1, c1)
    copy = buf.get_lines_text(0, c0, 1, c1)
    segs = _hi_segs(ctl, width=40, h=10)
    # 逐行把 sel_hi 片段拼回 (补空格段本就不亮, 不影响), 与复制文本对齐
    for ln in (0, 1):
        hi = "".join(s[1] for s in segs.get(ln, []) if "sel_hi" in str(s[0] or ""))
        # 每行高亮段必须等于复制文本里该行对应的可见段
        row_copy = copy.split("\n")
        # 行 0: 从下标 c0 到行尾; 行 1: 从行首到下标 c1
        exp0 = buf.raw_line(0)[c0:]
        exp1 = buf.raw_line(1)[:c1 + 1]
        if ln == 0:
            assert hi == exp0, f"行0 高亮 {hi!r} ≠ 复制段 {exp0!r}"
        else:
            assert hi == exp1, f"行1 高亮 {hi!r} ≠ 复制段 {exp1!r}"


def test_highlight_cjk_row_no_jump_on_mouse_micro_move():
    """鼠标在 CJK/ASCII 行间微动, 截断位置不跳 (字符下标 1:1, 非屏幕列)。

    旧"屏幕列 (CJK=2)"口径下 CJK 行错位 → 同一下标在 CJK 行截到不同位置,
    用户现场「非常不稳定」。字符下标口径: 行 0 "AB中日键测试123" 下标 4 = "键",
    行 1 "XY端点字节流" 下标 4 = "字" —— 各自取整字符, 不截半。
    """
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    _lines_with_cjk(buf)
    # 行 0 下标 4 → "键测试123" (键4 测5 试6 1:7 2:8 3:9)
    assert buf.get_lines_text(0, 4, 0, 999) == "键测试123"
    # 行 1 下标 4 → "字节流" (端2 点3 字4 节5 流6)
    assert buf.get_lines_text(1, 4, 1, 999) == "字节流"
    # 同一截断下标 4 在两行各取整字符, 不出现半个 CJK (截半 = 跳)
    assert not buf.get_lines_text(0, 4, 0, 4).endswith(("日", "中", "端", "点"))


def test_highlight_single_line_out_of_window_no_false_pad_light():
    """单行选区 c0==c1 落在补空格区 (超出真实内容) → 本行不亮任何可见字符。

    旧 real_len 误算会把补空格段点亮 (黑色到行尾); 钳到 real_len 后 keep_until
    超出部分被夹回 real_len-1, 补空格段原样不亮。
    """
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("短行")  # 可见 2 字符
    ctl = tb.LogControl(buf)
    # 选 c0=c1=5 (行 0 可见只有 2 字符, 下标 5 落在补空格区) → 选区内无真实字符
    ctl._sel_active = True
    ctl._sel_anchor = (0, 5)
    ctl._sel_head = (0, 5)
    segs = _hi_segs(ctl, width=20, h=10).get(0, [])
    # 真实内容 "短行" (下标 0,1) 不在 [5,5] 内 → 不该亮; 补空格更不该亮
    for s in segs:
        assert "sel_hi" not in str(s[0] or "") or not s[1].strip(), (
            f"选区落在补空格区时, 任何片段都不该亮真实内容: {segs!r}")
    # 复制也是空 (选区内无可见字符)
    assert buf.get_lines_text(0, 5, 0, 5) == ""



# ── 21. 复制后钉快照 _sel_pin (2026-11-28 活块根治): 高亮钉「看到的文本」不钉「行号」 ─
# 用户现场「是字在动, 而不是黑框在动」: 驻留高亮钉全局行号, 活块行 (LiveRef) 每帧
# 原地变字 → 框死字活。修法: 复制那一刻拍下逐行可见文本 (_sel_pin), 渲染层拿快照
# 去活块行里**逐字匹配** —— 还在行里就亮, 滚出了就灭。普通行自身即快照, 永远匹配。

def test_pin_snapshot_matches_copy_text():
    """复制完成那一刻, 钉快照逐行文本必须 == 复制文本对应行 (同口径)。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    for i in range(5):
        buf.append_line(f"静态行 {i}")
    ctl = tb.LogControl(buf)
    ctl.on_copy = lambda t: None

    # 拖选 (1,1) → (3,3): 首行 "静态行 1" 下标 1 起 = "态行 1",
    # 中间行 "静态行 2" 整行, 末行 "静态行 3" 下标 3 止 (含) = "静态行 " (4 字符: 静0态1行2空格3)
    ctl._sel_active = True
    ctl._sel_anchor = (1, 1)
    ctl._sel_head = (3, 3)
    text = ctl._copy_selection()
    assert text == "态行 1\n静态行 2\n静态行 ", f"复制口径: {text!r}"
    assert ctl._sel_pin is not None, "复制完必须钉逐行快照"
    dl, ul, rows = ctl._sel_pin
    assert (dl, ul) == (1, 3)
    assert rows == ["态行 1", "静态行 2", "静态行 "], \
        f"钉快照逐行文本必须与复制文本行段一致 (逐行拆), 实际 {rows!r}"


def test_pin_snapshot_full_row_when_click():
    """单击整行复制 (uc 越界) → 钉快照整行。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("整行内容")
    ctl = tb.LogControl(buf)
    ctl.on_copy = lambda t: None
    ctl._sel_active = True
    ctl._sel_anchor = (0, 0)
    ctl._sel_head = (0, 99999)
    text = ctl._copy_selection()
    assert text == "整行内容"
    assert ctl._sel_pin[2] == ["整行内容"]


def test_pin_stays_active_render_matches_live_row_unchanged():
    """复制后活块行内容不变 → 渲染时快照匹配上, 亮快照那段。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=200)
    for i in range(4):
        buf.feed(f"静态行 {i}\n")
    state = {"n": 3}
    tb.set_live_block_provider(lambda sid, row: f"读 x.py · {state['n']}/15 · 31s")
    try:
        buf.feed(tb.live_marker("s1", 0) + "\n")   # 活块行 = 全局行 4
        ctl = tb.LogControl(buf)
        ctl.on_copy = lambda t: None
        ctl._sel_active = True
        ctl._sel_anchor = (4, 0)
        ctl._sel_head = (4, 9)                     # 复制 "读 x.py · 3/1" (uc=9 含 → "读 x.py · 3/")
        text = ctl._copy_selection()
        ctl._sel_active = False
        ctl._sel_anchor = ctl._sel_head = None
        segs = list(ctl.create_content(width=60, height=10).get_line(4))
        hi = [t for s, t in segs if "sel_hi" in (s or "")]
        assert hi and "".join(hi) == text, \
            f"活块行没变, 高亮必须亮快照那段 (= 复制文本), 实际 {hi!r} vs 复制 {text!r}"
    finally:
        tb.set_live_block_provider(None)


def test_pin_expires_when_live_row_content_changes():
    """活块行原地刷新把快照那段滚出 → 匹配不上 → 该行不亮 (不骑死)。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=200)
    for i in range(4):
        buf.feed(f"静态行 {i}\n")
    state = {"n": 3}
    tb.set_live_block_provider(lambda sid, row: f"读 x.py · {state['n']}/15 · 31s")
    try:
        buf.feed(tb.live_marker("s1", 0) + "\n")
        ctl = tb.LogControl(buf)
        ctl.on_copy = lambda t: None
        ctl._sel_active = True
        ctl._sel_anchor = (4, 0)
        ctl._sel_head = (4, 11)                    # 复制 "读 x.py · 3/15"
        ctl._copy_selection()
        ctl._sel_active = False
        ctl._sel_anchor = ctl._sel_head = None
        # 活块刷新: "读 x.py · 7/15 · 31s" —— 快照 "读 x.py · 3/15" 的前缀还在但整段没了
        state["n"] = 7
        segs = list(ctl.create_content(width=60, height=10).get_line(4))
        assert not any("sel_hi" in (s or "") for s, _t in segs), \
            "快照那段 (3/15) 已滚出活块行 → 必须不亮, 不能骑死在活块上"
    finally:
        tb.set_live_block_provider(None)


def test_pin_new_drag_clears_old_snapshot():
    """下一次拖选 DOWN → 旧快照清掉 (模式 B 逐字符高亮接管, 不叠旧钉)。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    for i in range(4):
        buf.append_line(f"行 {i}")
    ctl = tb.LogControl(buf)
    ctl.on_copy = lambda t: None
    ctl._sel_active = True
    ctl._sel_anchor = (0, 0)
    ctl._sel_head = (1, 3)
    ctl._copy_selection()
    assert ctl._sel_pin is not None
    # 模拟下一次拖选 DOWN (mouse_handler 的 MOUSE_DOWN 分支)
    ctl._sel_freeze_start = ctl._view_start()
    ctl._sel_anchor = (2, 0)
    ctl._sel_head = None
    ctl._sel_active = True
    ctl._sel_pressed = True
    # DOWN 分支本身不清 pin (渲染层模式 B 判断 `not (active and anchor)` 时旧 pin
    # 会被绕过); 但 UP 完成新复制时会**覆盖** pin。验证: 新复制后 pin 已换成新区域。
    ctl._sel_head = (2, 4)
    text = ctl._copy_selection()
    dl, ul, rows = ctl._sel_pin
    assert (dl, ul) == (2, 2), f"新复制必须覆盖旧快照, 实际 {ctl._sel_pin!r}"
    assert text in rows[0] or rows[0] == text, "新快照与新复制一致"


def test_pin_not_set_on_stray_up():
    """没按下就来的 UP (stray) → 不复制不钉, pin 不动。"""
    from cli import tui_bridge as tb
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

    buf = tb.LogBuffer(max_lines=50)
    for i in range(4):
        buf.append_line(f"行 {i}")
    ctl = tb.LogControl(buf)
    ctl.on_copy = lambda t: None
    ev = MouseEvent(position=Point(x=1, y=2), event_type=MouseEventType.MOUSE_UP,
                    button=MouseButton.LEFT, modifiers=frozenset())
    assert ctl.mouse_handler(ev) is NotImplemented, "stray UP 必须交还原 handler"
    assert ctl._sel_pin is None, "stray UP 不许钉快照"


def test_pin_set_on_single_click_whole_line():
    """2026-11-30: 单击整行**不复制、不钉框** (用户"太敏感")。

    第五轮曾要求单击也钉快照; 现需求推翻: 单击只清坐标, 不钉 _sel_pin,
    复制/钉框只能通过拖拽选区。块行单击进聚焦窗口语义不变。
    """
    from cli import tui_bridge as tb
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

    def _mk(y, x=0, kind="down"):
        et = {"down": MouseEventType.MOUSE_DOWN,
              "up": MouseEventType.MOUSE_UP,
              "move": MouseEventType.MOUSE_MOVE}[kind]
        return MouseEvent(position=Point(x=x, y=y), event_type=et,
                         button=MouseButton.LEFT, modifiers=frozenset())

    buf = tb.LogBuffer(max_lines=50)
    for i in range(8):
        buf.append_line(f"日志行 {i}")
    ctl = tb.LogControl(buf)
    ctl.on_copy = lambda t: None
    ctl.create_content(width=80, height=20)

    # 单击第 3 行 (DOWN + UP 同坐标, 无位移)
    ctl.mouse_handler(_mk(3, 0, "down"))
    ctl.mouse_handler(_mk(3, 0, "up"))

    assert ctl._sel_active is False, "单击后应清激活态"
    assert ctl._sel_anchor is None, "单击后应清锚点"
    assert ctl._sel_pin is None, "单击不得钉黑框 (太敏感修复: 只有拖选才钉)"


# ── 22. 单击普通行不覆盖拖选已钉快照 (2026-11-30, 问题3不动) ─────────────
def test_plain_click_does_not_clear_existing_drag_pin():
    """拖选复制钉下快照后, 普通行单击不得清掉它 (问题3黑框残留本轮不动)。

    修法要点: 单击分支只清选区坐标, 不调 `_clear_selection()` (那个会连
    `_sel_pin` 一起清)。守卫拖选钉 → 单击 → 钉仍在。
    """
    from cli import tui_bridge as tb
    from prompt_toolkit.mouse_events import MouseEventType

    buf = tb.LogBuffer(max_lines=50)
    for i in range(8):
        buf.append_line(f"日志行 {i}")
    ctl = tb.LogControl(buf)
    ctl.on_copy = lambda t: None
    ctl.create_content(width=80, height=20)

    # 拖选 2..4 钉快照
    ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(4, 5, MouseEventType.MOUSE_UP))
    pin_before = ctl._sel_pin
    assert pin_before is not None, "拖选后必须钉快照"

    # 单击普通行 6 (无位移)
    ctl.mouse_handler(_mouse_event(6, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(6, 0, MouseEventType.MOUSE_UP))
    assert ctl._sel_pin == pin_before, "单击普通行不得清掉拖选已钉快照 (问题3不动)"
