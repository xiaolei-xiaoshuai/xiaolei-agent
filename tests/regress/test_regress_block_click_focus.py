"""回归守卫: 鼠标点块 → 进该子代理的聚焦窗口 (2026-10-30 现场「那个方块还是点不动」)。

现场（用户截图）:
    主时间线里明明画出了
        ╭─ ● 任务：搜索百度热推… · general ──── ctrl+f ⏎ 查看 ─╮
    但鼠标点上去毫无反应 —— 块只接了键位入口（`ctrl+f → ↑↓ → ⏎`），
    `LogControl` 只处理滚轮，点击直接落到"没人接"，于是"点不动"。

根因:
    1. `tui_bridge.LogControl` 没有 `mouse_handler` → prompt_toolkit 派发点击时
       只能交给 Window 默认处理（对非 focusable 控件 = 空操作）。
    2. 就算接了，也没有"行号 → 子代理 sid"的映射。日志缓冲是
       `deque(maxlen=3000)`，**左端溢出会让行号漂移** —— 点击时现查行号会指到
       隔壁（点到别的块 / 点到普通行）。

修法:
    1. `LogBuffer.sids_for_range(start, count)` — 渲染期把"可视区间每行的 sid"
       拍成快照（快照与后续落行无关，天然免疫 deque 溢出）。
    2. `LogControl.create_content` 每帧刷新快照 `_click_sids`，与本次渲染同一份
       `start/count`，保证鼠标 y 与行号对齐。
    3. `LogControl.mouse_handler` 只认 MOUSE_UP/MOUSE_DOWN，命中块行就调
       `on_line_click(sid)`；非块行返回 `NotImplemented`（不影响其它交互）。
    4. `pt_app._install_mouse_scroll` 把 `on_line_click` 接到 `_on_block_click`，
       后者走 `_enter_view_focus` —— **纯显示层**，不入队、不切 session。

守卫（对应上表，逐条锁死）:
    1. 快照: LiveRef 行 = 该 sid，普通行 = 空串，越界安全。
    2. 点块任意一行 → 回调收到该 sid（块是 4 行一组，不是只有顶行能点）。
    3. 点普通行 → 不触发回调（返回 NotImplemented，交回 Window）。
    4. deque 溢出后点击仍指向"当时那一行"的 sid（快照语义，不是现查）。
    5. 上翻（scroll_back）后 y 仍映射到屏幕上的那一行（start 随滚动变化）。
    6. pt_app 接线: `_install_mouse_scroll` 装上回调；`_on_block_click` 进聚焦窗口
       且 **不提交命令**（`_line_queue` 空）。
"""
from __future__ import annotations

import pytest


# ── 1. 快照: LiveRef 行带 sid, 普通行空串 ────────────────────────────────

def test_sids_for_range_maps_refs_and_plain_lines():
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("普通日志行")
    buf.feed(tb.live_marker("s1", 0) + "\n")
    buf.feed(tb.live_marker("s1", 1) + "\n")
    buf.append_line("又一行普通")
    buf.feed(tb.live_marker("s2", 0) + "\n")

    assert buf.sids_for_range(0, 5) == ("", "s1", "s1", "", "s2")
    # 越界不炸 (可视区比内容高时必然发生)
    assert buf.sids_for_range(3, 4) == ("", "s2", "", "")
    assert buf.sids_for_range(0, 0) == ()


# ── 2/3. 点块任意一行进窗口; 点普通行不触发 ──────────────────────────────

def _mouse(y: int, kind=None):
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

    return MouseEvent(position=Point(x=5, y=y),
                      event_type=kind or MouseEventType.MOUSE_UP,
                      button=MouseButton.LEFT, modifiers=frozenset())


def _control_with_block():
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=50)
    buf.append_line("起跑前一行")
    for row in range(4):                       # 一个 4 行块
        buf.feed(tb.live_marker("s1", row) + "\n")
    buf.feed(tb.live_marker("s2", 0) + "\n")
    ctl = tb.LogControl(buf)
    hits = []
    ctl.on_line_click = hits.append
    ctl.create_content(width=80, height=10)
    return ctl, hits


def test_click_any_row_of_block_enters_focus():
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, hits = _control_with_block()
    for y in range(1, 5):                      # 块占 y=1..4 (4 行)
        ctl.mouse_handler(_mouse(y, MouseEventType.MOUSE_DOWN))
        ctl.mouse_handler(_mouse(y))
    assert hits == ["s1", "s1", "s1", "s1"], "块是 4 行一组, 点任意一行都算点块"
    ctl.mouse_handler(_mouse(5, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse(5))               # s2 的块只有 1 行
    assert hits[-1] == "s2"


def test_click_plain_line_does_not_trigger():
    from prompt_toolkit.mouse_events import MouseEventType
    ctl, hits = _control_with_block()
    ctl.mouse_handler(_mouse(0, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse(0))   # 纯单击无位移 → 走点块进窗口语义
    assert hits == [], "普通行不得进聚焦窗口"


def test_scroll_event_is_not_a_click():
    from prompt_toolkit.mouse_events import MouseEventType

    ctl, hits = _control_with_block()
    assert ctl.mouse_handler(_mouse(2, MouseEventType.SCROLL_UP)) is NotImplemented
    assert hits == [], "滚轮不是点击 (滚轮由 pt_app 的包装器处理)"


# ── 4. deque 溢出: 点击仍指向"当时那一行" ────────────────────────────────

def test_overdrop_does_not_shift_click_target():
    from cli import tui_bridge as tb
    from prompt_toolkit.mouse_events import MouseEventType

    buf = tb.LogBuffer(max_lines=12)
    buf.append_line("头")
    for row in range(4):
        buf.feed(tb.live_marker("s1", row) + "\n")
    ctl = tb.LogControl(buf)
    hits = []
    ctl.on_line_click = hits.append
    ctl.create_content(width=80, height=10)

    # 渲染后疯狂落行 → deque 左端溢出, 行号整体前移
    for i in range(20):
        buf.append_line(f"溢出行 {i}")

    ctl.mouse_handler(_mouse(1, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse(1))               # 点"渲染时"的第 1 行 (s1 的块顶)
    assert hits == ["s1"], "行号漂移不该把点击带到隔壁 (靠渲染期快照)"


# ── 5. 上翻后 y 仍指向屏幕上的那一行 ─────────────────────────────────────

def test_scroll_back_keeps_y_aligned_to_screen_row():
    from cli import tui_bridge as tb
    from prompt_toolkit.mouse_events import MouseEventType

    buf = tb.LogBuffer(max_lines=100)
    for i in range(10):
        buf.append_line(f"普通 {i}")
    for row in range(4):
        buf.feed(tb.live_marker("s9", row) + "\n")

    ctl = tb.LogControl(buf)
    hits = []
    ctl.on_line_click = hits.append
    # 可视区 10 行, 内容 14 行 → start=4: y=0..5 是普通行, 块在 y=6..9
    ctl.create_content(width=80, height=10)
    ctl.mouse_handler(_mouse(0, MouseEventType.MOUSE_DOWN))

    ctl.mouse_handler(_mouse(0))
    assert hits == [], "跟随最新时 y=0 是普通行"
    ctl.mouse_handler(_mouse(6, MouseEventType.MOUSE_DOWN))

    ctl.mouse_handler(_mouse(6))
    assert hits == ["s9"], "块顶在 y=6"

    hits.clear()
    ctl.scroll(3)                              # 上翻 3 行 → start 前移到 1
    ctl.create_content(width=80, height=10)
    ctl.mouse_handler(_mouse(6, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse(6))               # y=6 现在是普通行
    assert hits == [], "上翻后 y=6 是普通行, 不该进窗口"
    ctl.mouse_handler(_mouse(9, MouseEventType.MOUSE_DOWN))
    ctl.mouse_handler(_mouse(9))               # 块被往下推了 3 行 → 底行是块顶
    assert hits == ["s9"], "上翻后块顶移到 y=9"


# ── 6. pt_app 接线: 点块 = 进聚焦窗口, 不入队 ────────────────────────────

def _session():
    from cli.pt_app import PTInputSession
    from cli.command_parser import CommandParser

    class FakeCli:
        command_parser = CommandParser()
        session_provider = None
        subagent_focus = None
        view_focus = None

    return PTInputSession(FakeCli(), persistent=True)


def test_install_mouse_wires_click_callback():
    s = _session()
    s._install_mouse_scroll()
    assert s._log_control.on_line_click is not None, "点块回调必须接上"


def test_block_click_enters_focus_without_queueing():
    s = _session()
    s._install_mouse_scroll()
    assert s._on_block_click("saa1") is None
    assert s._view_focus_sid == "saa1", "点块 = 进该子代理聚焦窗口"
    assert s._log_control.buffer is s._view_focus_buf, "日志区数据源应换成聚焦缓冲"
    assert s._line_queue is None or s._line_queue.empty(), \
        "点块是纯显示层: 绝不能提交命令 (提交=排队=点了像没反应)"


def test_block_click_same_sid_is_idempotent():
    s = _session()
    s._install_mouse_scroll()
    s._on_block_click("saa1")
    fp = s._view_focus_fp
    s._on_block_click("saa1")                  # 再点同一块
    assert s._view_focus_sid == "saa1"
    assert s._view_focus_fp is fp, "重复点同一块不重排 (不刷屏)"


def test_block_click_while_focusing_another_switches():
    s = _session()
    s._install_mouse_scroll()
    s._on_block_click("saa1")
    s._on_block_click("sbb2")
    assert s._view_focus_sid == "sbb2", "点另一个块 = 换窗口, 不是继续看旧块"


# ── 7. 真链路: 往 app 灌真 SGR 点击 → 进聚焦窗口 (端到端) ─────────────────

def _drive(session, steps, timeout: float = 8.0):
    """跑常驻 app, 依次执行 steps(inp) (与 test_regress_tui_mouse_and_dialogs 同法)。"""
    import asyncio

    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def _run():
        with create_pipe_input() as inp:
            session._app.input = inp
            session._app.output = DummyOutput()
            task = asyncio.create_task(session.run_persistent())
            await asyncio.sleep(0.1)
            try:
                await steps(inp)
            finally:
                session.close()
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    asyncio.run(asyncio.wait_for(_run(), timeout))


def test_real_mouse_click_on_block_enters_focus():
    """真 SGR 左键点击块所在屏幕行 → 进该子代理聚焦窗口。

    与 §2/3 的区别: 这条**不直接调 mouse_handler**, 而是把字节序列灌进
    真 `Application` (走 prompt_toolkit 的 `yx_to_rowcol` 坐标换算 + 控件派发),
    证明"用户真的点得到"。块行位次从渲染期快照里取 (不猜布局高度)。
    """
    import asyncio

    from cli import tui_bridge as tb

    s = _session()
    seen = {}

    async def steps(inp):
        for row in range(4):                       # 4 行块 (live 引用行)
            s._log_buffer.feed(tb.live_marker("scls", row) + "\n")
        s._invalidate()
        await asyncio.sleep(0.3)                   # 等一帧真渲染
        sid_rows = [i for i, v in enumerate(s._log_control._click_sids) if v == "scls"]
        seen["rows"] = sid_rows
        if not sid_rows:
            return
        y = sid_rows[1] + 1                        # SGR 坐标 1-based, 点块第 2 行
        inp.send_text(f"\x1b[<0;5;{y}M")           # 左键按下
        await asyncio.sleep(0.1)
        inp.send_text(f"\x1b[<0;5;{y}m")           # 左键松开
        await asyncio.sleep(0.25)
        seen["sid"] = s._view_focus_sid

    _drive(s, steps)
    assert seen["rows"], "块行没进可视区 (渲染快照为空)"
    assert len(seen["rows"]) == 4, "块是 4 行一组"
    assert seen.get("sid") == "scls", "真鼠标点击必须进该子代理的聚焦窗口"

