"""回归: TUI 日志区拖选边缘自动滚屏 (sticky edge 跟手, 2026-12-19)。

现场 (用户原话): 「你从下面往上面拉, 它只能到窗口这, 它没法自动往下/上
继续走 —— 不会根据鼠标还在拉就继续拉的那种感觉。」
对应 2026-11-08 拖选记录遗留项「拖选无自动滚屏 (鼠标停在边缘不会滚动日志)」:
拖选期间可视窗口起点被冻结 (`_sel_freeze_start`, 防活流新行把选区吹走),
选区因此被关在一个屏幕窗口里, 屏外日志拖不出来。

修法 (单一滚屏权威):
    - `LogControl` MOVE 时记下鼠标停在**上边缘区 (y<=1) / 下边缘区
      (y>=H-2)** 的方向 `_sel_edge_follow` (每次 MOVE 都重记, 离开边缘即清);
    - pt_app `_drag_follow_loop` (~0.1s/tick) 调 `LogControl.drag_edge_step()`
      把冻结窗口沿该方向推 `max(1, H//10)` 行, 撞到缓冲顶/底停;
    - 选区坐标是全局行号, 窗口挪了选区跟着伸出可视区, `_copy_selection`
      口径不变。MOVE 本身不滚屏 (避免 MOVE+计时器双速), 松手/丢释放事件
      立刻清边缘标记。

修复前 (red): `LogControl` 没有 `_sel_edge_follow` / `drag_edge_step`,
拖选到窗口边缘就停, 屏外内容选不出来。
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


def _make_ctl(n_lines=40, height=10, with_copy_hook=True):
    """40 行缓冲 + 10 行可视窗 → 窗口只显示 30..39, 屏外还有 0..29。"""
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=100)
    for i in range(n_lines):
        buf.append_line(f"日志行 {i}")
    ctl = tb.LogControl(buf)
    ctl.create_content(width=80, height=height)
    copied = []
    if with_copy_hook:
        ctl.on_copy = copied.append
    return ctl, buf, copied


# ── 1. 字段/方法存在 (修复前直接 AttributeError → red) ────────────────────

def test_edge_follow_fields_exist():
    ctl, _, _ = _make_ctl()
    assert hasattr(ctl, "_sel_edge_follow"), "修复前 LogControl 没有 _sel_edge_follow"
    assert ctl._sel_edge_follow is None
    assert callable(getattr(ctl, "drag_edge_step", None)), "修复前没有 drag_edge_step"
    # 非拖选态一律 False, 近零开销
    assert ctl.drag_edge_step() is False


# ── 2. 上边缘: 停在窗口顶 → 窗口向上推, 选区伸出屏外 (用户主诉) ───────────

def test_top_edge_drag_scroll_follows_upward():
    """DOWN 在窗内, 拖到顶边 (y=0): 跟手向上推窗口, 复制包含屏外旧日志。"""
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, buf, copied = _make_ctl()  # 窗口 30..39
    # 按下列 9999 (末行整行保留) / 抬起列 0 (首行整行保留) —— 反向拖选列对调
    # 后: 首行=抬起行列, 末行=按下行列 (get_lines_text 的字节流截断语义)。
    ctl.mouse_handler(_mouse_event(3, 9999, MouseEventType.MOUSE_DOWN))   # 锚点=全局 33
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_MOVE))     # 顶边缘区
    assert ctl._sel_edge_follow == "up", "停在顶边缘必须记下上跟手方向"

    # 计时器逐步推窗口 (每 tick max(1, 10//10)=1 行), 推到缓冲顶停
    n = 0
    while ctl.drag_edge_step():
        n += 1
        assert n < 40, "推到缓冲顶必须停, 不许无限滚"
    assert ctl._sel_freeze_start == 0, f"应推到缓冲顶 (0), 实际 {ctl._sel_freeze_start}"
    assert ctl.drag_edge_step() is False, "缓冲顶之后必须停住"

    # 在顶行松手: 选区 = 全局 [0, 33] —— 屏外旧日志也选上了
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_UP))
    assert len(copied) == 1, f"拖出屏外内容必须成功复制, 实际 {copied}"
    text = copied[0]
    assert "日志行 0" in text, "屏外旧日志必须进复制文本"
    assert "日志行 33" in text
    assert "日志行 34" not in text, "选区上边界不许越过锚点"


def test_top_edge_partial_step_then_release_midway():
    """只推几步就松手: 窗口停在中间位置, 复制的是中间那段 (不越界)。"""
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, _, copied = _make_ctl()  # 窗口 30..39
    ctl.mouse_handler(_mouse_event(5, 9999, MouseEventType.MOUSE_DOWN))   # 锚点=全局 35
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_MOVE))
    assert ctl.drag_edge_step() is True    # 30 → 29
    assert ctl.drag_edge_step() is True    # 29 → 28
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_UP))
    assert len(copied) == 1
    text = copied[0]
    assert "日志行 28" in text, "窗口推两步后顶行=28, 必须进复制文本"
    assert "日志行 27" not in text, "没推到的行不许进选区"
    assert "日志行 35" in text


# ── 3. 下边缘: 停在窗口底 → 跟手向下, 跟住还在进的新日志 ──────────────────

def test_bottom_edge_drag_follows_new_lines():
    """下边缘跟手 + 拖选期间新行进来: 窗口持续跟住最新, 复制含新行。"""
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, buf, copied = _make_ctl()  # 窗口 30..39, total=40
    # 正向拖选: 首行=按下行 (按下列 0 → 整行), 末行=抬起行 (抬起列 9999 → 整行)
    ctl.mouse_handler(_mouse_event(7, 0, MouseEventType.MOUSE_DOWN))   # 锚点=全局 37
    ctl.mouse_handler(_mouse_event(9, 0, MouseEventType.MOUSE_MOVE))   # 底边缘区 (y>=H-2)
    assert ctl._sel_edge_follow == "down", "停在底边缘必须记下下跟手方向"

    buf.append_line("日志行 40")
    assert ctl.drag_edge_step() is True    # 30 → 31 (total=41 → 底=31)
    assert ctl.drag_edge_step() is False   # 已贴底, 停住

    ctl.mouse_handler(_mouse_event(9, 9999, MouseEventType.MOUSE_UP))
    assert len(copied) == 1
    text = copied[0]
    assert "日志行 40" in text, "跟住新行必须进复制文本"
    assert "日志行 37" in text


def test_bottom_edge_clamped_not_past_buffer_end():
    """下推不许越过 `total - view_height` (窗口底必须停在最新行)。"""
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, buf, _ = _make_ctl()  # total=40, H=10 → start_max=30 (当前已贴底)
    ctl.mouse_handler(_mouse_event(8, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(9, 0, MouseEventType.MOUSE_MOVE))
    assert ctl.drag_edge_step() is False, "已贴底时下跟手必须停, 不许越界"
    assert ctl._sel_freeze_start == 30


# ── 4. 中间区 / 非拖选态: 不跟手 ───────────────────────────────────────────

def test_middle_zone_no_follow():
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, _, _ = _make_ctl()
    ctl.mouse_handler(_mouse_event(5, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(5, 0, MouseEventType.MOUSE_MOVE))   # 窗中间
    assert ctl._sel_edge_follow is None, "窗中间不许记跟手方向"
    assert ctl.drag_edge_step() is False
    assert ctl._sel_freeze_start == 30, "没跟手时窗口不许动 (冻结快照不变)"


def test_no_press_no_follow():
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, _, _ = _make_ctl()
    # 没按下就来的 MOVE: 裸移动一律 NotImplemented, 边缘标记保持 None
    assert ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_MOVE)) is NotImplemented
    assert ctl._sel_edge_follow is None
    assert ctl.drag_edge_step() is False


# ── 5. 松手 / 丢释放事件: 立刻停跟手 ──────────────────────────────────────

def test_release_stops_follow():
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, _, _ = _make_ctl()
    ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_MOVE))
    assert ctl._sel_edge_follow == "up"
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_UP))
    assert ctl._sel_edge_follow is None, "松手必须清跟手方向"
    assert ctl._sel_pressed is False
    assert ctl.drag_edge_step() is False, "松手后窗口不许再被推"


def test_lost_release_stops_follow():
    """终端只报『无按键移动』(丢了释放事件) → 就地定稿 + 停跟手。"""
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, _, copied = _make_ctl()
    ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_MOVE))
    ctl.mouse_handler(_mouse_event(2, 0, MouseEventType.MOUSE_MOVE, button="NONE"))
    assert ctl._sel_edge_follow is None
    assert ctl._sel_pressed is False
    assert len(copied) == 1, "丢释放事件仍要就地定稿复制"
    assert ctl.drag_edge_step() is False


def test_new_down_reset_edge_direction():
    """新一轮拖选: DOWN 重置方向, 旧轮的方向标记不许串场。"""
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, _, _ = _make_ctl()
    ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_MOVE))
    assert ctl._sel_edge_follow == "up"
    ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_UP))
    # 新一轮按下在中间 → 方向必须被重置, 上一轮的 "up" 不许残留
    ctl.mouse_handler(_mouse_event(5, 0, MouseEventType.MOUSE_DOWN))
    assert ctl._sel_edge_follow is None


# ── 6. pt_app 接线 (源码结构守卫: 计时器存在且是唯一滚屏权威) ─────────────

def test_pt_app_drag_follow_loop_wired():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "cli" / "pt_app.py").read_text()
    assert "async def _drag_follow_loop" in src, "pt_app 缺 _drag_follow_loop"
    assert "drag_edge_step()" in src, "计时器必须调 LogControl.drag_edge_step"
    assert "asyncio.ensure_future(self._drag_follow_loop())" in src, \
        "run_persistent 没起 _drag_follow_loop task"
    assert "drag_follow" in src and "_t.cancel()" in src, "退出路径必须 cancel 新 task"


def test_move_does_not_scroll_window():
    """MOVE 本身不滚屏 (单一权威=计时器): 顶行 MOVE 不动冻结窗口。"""
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, _, _ = _make_ctl()
    ctl.mouse_handler(_mouse_event(3, 0, MouseEventType.MOUSE_DOWN))
    start_before = ctl._sel_freeze_start
    for _ in range(5):
        ctl.mouse_handler(_mouse_event(0, 0, MouseEventType.MOUSE_MOVE))
    assert ctl._sel_freeze_start == start_before, \
        "MOVE 不许直接推窗口 (双速根因), 只记方向; 窗口由计时器推"
