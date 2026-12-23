"""回归守卫 — 全屏 TUI 的鼠标滚轮 + 同步弹窗 (2026-10-29 用户现场)。

两个 bug:
  1. **滚轮被当成 ↑ 键**: 未开鼠标上报时, 终端 (macOS Terminal / iTerm) 把滚轮
     翻译成 ↑/↓ 转义序列 → 用户一滚就把历史输入翻出来 ("显示我之前说的话")。
     修法: `Application(mouse_support=True)` + 把 SGR 滚轮事件 / 老式
     `\\x1b[62~` 序列都接到日志滚动上; 真正的 ↑ 键仍然翻历史 (不该误伤)。
  2. **"/switch 弹窗不受支持"**: 主 REPL 的 TUI 循环在事件循环线程里 `await
     _dispatch(...)`, 命令处理器内部是同步写法的 curses 选择器 / `input()` ——
     在事件循环线程里只能阻塞(冻 UI)或降级成"不支持"。修法:
     `cli.tui_bridge.maybe_offload()` 把同步 handler 丢 worker 线程, 弹窗走
     `pick_blocking()` / `blocking_input()`, 由事件循环线程画。
"""
import asyncio
import sys
import threading
from pathlib import Path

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
    chat_history = []


def _session(persistent: bool = True):
    from cli.pt_app import PTInputSession
    return PTInputSession(_FakeCli(), persistent=persistent)


def _drive(session, steps, timeout: float = 5.0):
    """跑常驻 app, 依次执行 steps(inp) 里的动作 (async 可调用)。"""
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


# ── 1. 鼠标上报开关 ─────────────────────────────────────────────────────────

def test_persistent_app_enables_mouse_support():
    assert _session(True)._app.mouse_support() is True, \
        "不开鼠标上报, 滚轮就会被终端翻译成 ↑↓"
    assert _session(False)._app.mouse_support() is False, "内联老路径不该动"


def test_mouse_support_can_be_disabled_by_env(monkeypatch):
    """回退开关: XIAOLEI_TUI_MOUSE=0 → 不开鼠标上报 (可正常拖选文本)。"""
    monkeypatch.setenv("XIAOLEI_TUI_MOUSE", "0")
    assert _session(True)._app.mouse_support() is False


# ── 2. 滚轮滚日志, 不翻历史 ─────────────────────────────────────────────────

def test_wheel_up_scrolls_log_without_recalling_history():
    """SGR 滚轮 (xterm/iTerm 现代编码) → 滚日志, 且输入框内容不变。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        for i in range(60):
            s._log_buffer.feed(f"line {i}\n")
        await asyncio.sleep(0.1)
        inp.send_text("\x1b[<64;10;5M")          # wheel up @ (10,5)
        await asyncio.sleep(0.2)
        seen["up"] = (s._log_control.scroll_back, s._input_buffer.text)
        inp.send_text("\x1b[<65;10;5M")          # wheel down
        await asyncio.sleep(0.2)
        seen["down"] = (s._log_control.scroll_back, s._input_buffer.text)

    _drive(s, steps)
    assert seen["up"][0] > 0, "滚轮上滑必须滚日志"
    assert seen["up"][1] == "", f"滚轮不能翻历史 (输入框被写了): {seen['up'][1]!r}"
    assert seen["down"][0] == 0, "滚轮下滑应回到最新"


def test_legacy_wheel_sequence_also_scrolls_log():
    """老式终端把滚轮发成 `\\x1b[62~` / `\\x1b[63~` —— 也必须滚日志。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        for i in range(60):
            s._log_buffer.feed(f"line {i}\n")
        await asyncio.sleep(0.1)
        inp.send_text("\x1b[62~")
        await asyncio.sleep(0.2)
        seen["up"] = (s._log_control.scroll_back, s._input_buffer.text)

    _drive(s, steps)
    assert seen["up"][0] > 0, "老式滚轮序列也要滚日志"
    assert seen["up"][1] == ""


def test_real_arrow_up_still_recalls_history():
    """对照组: 真正的 ↑ 键必须还能翻历史 (别把好功能一起修没了)。"""
    from prompt_toolkit.history import InMemoryHistory

    s = _session(True)
    s._input_buffer.history = InMemoryHistory()   # 不碰真实 ~/.xiaolei/history

    async def steps(inp):
        inp.send_text("first-command\r")
        await asyncio.sleep(0.15)
        inp.send_text("\x1b[A")
        await asyncio.sleep(0.2)
        assert s._input_buffer.text == "first-command", \
            f"↑ 键应恢复上一条输入, 实际 {s._input_buffer.text!r}"

    _drive(s, steps)


# ── 3. 同步 handler 丢 worker 线程 ──────────────────────────────────────────

class _LoopThreadSession:
    """假装"当前就在 TUI 事件循环线程里"。"""

    def on_loop_thread(self) -> bool:
        return True


def test_maybe_offload_moves_sync_fn_off_the_loop_thread(monkeypatch):
    from cli import tui_bridge

    monkeypatch.setattr(tui_bridge, "_session", _LoopThreadSession())

    async def _run():
        return await tui_bridge.maybe_offload(threading.current_thread)

    worker = asyncio.run(_run())
    assert worker is not threading.main_thread(), \
        "同步命令逻辑必须在 worker 线程里跑, 否则弹窗只能降级"


def test_maybe_offload_is_passthrough_without_tui(monkeypatch):
    from cli import tui_bridge

    monkeypatch.setattr(tui_bridge, "_session", None)

    async def _run():
        return await tui_bridge.maybe_offload(threading.current_thread)

    assert asyncio.run(_run()) is threading.main_thread(), "非 TUI 路径不该多开线程"


def test_handle_command_offloads_sync_handler(monkeypatch):
    """/switch 这类同步 handler 在 TUI 里必须跑到 worker 线程 (弹窗才能工作)。"""
    import cli.enhanced_cli as ec
    from cli import tui_bridge
    from cli.command_parser import CommandType, ParsedCommand

    monkeypatch.setattr(tui_bridge, "_session", _LoopThreadSession())
    seen = {}

    class _Stub:
        def handle_switch(self, parsed_cmd=None):
            seen["thread"] = threading.current_thread()
            seen["cmd"] = parsed_cmd
            return None

        def handle_smart_request(self, *a, **kw):  # pragma: no cover
            raise AssertionError("不该掉到 smart_request")

    fake = ec.EnhancedCLI.__new__(ec.EnhancedCLI)
    fake.session_handler = _Stub()
    fake.chat_handler = _Stub()
    cmd = ParsedCommand()
    cmd.command_type = CommandType.SWITCH
    cmd.action = ""
    cmd.remaining = ""
    cmd.is_command = True

    asyncio.run(ec.EnhancedCLI.handle_command(fake, cmd))
    assert seen["thread"] is not threading.main_thread()


def test_maybe_offload_runs_async_handler_on_loop_thread(monkeypatch):
    """async handler 必须在事件循环线程 await, 不能丢 worker 线程 (否则协程无人 await)。"""
    from cli import tui_bridge

    monkeypatch.setattr(tui_bridge, "_session", _LoopThreadSession())
    seen = {}

    async def async_handler():
        seen["thread"] = threading.current_thread()
        await asyncio.sleep(0.01)
        return "async result"

    async def _run():
        result = await tui_bridge.maybe_offload(async_handler)
        seen["result"] = result

    asyncio.run(_run())
    assert seen["thread"] is threading.main_thread(), \
        "async handler 必须在事件循环线程跑, 否则协程无人 await"
    assert seen["result"] == "async result", "async handler 返回值必须透传"


def test_maybe_offload_lambda_wrapping_async_method_awaits_coroutine(monkeypatch):
    """2026-11-28 修复: lambda 包 async 方法 (handler_map 模式) 不能产生
    'coroutine was never awaited' RuntimeWarning。

    enhanced_cli.py 的 handler_map 把每个 handler 包成 lambda:
        CommandType.ORCHESTRATE: lambda: self.chat_handler.handle_orchestrate(parsed_cmd)

    lambda 本身不是 async def, inspect.iscoroutinefunction(lambda) → False,
    旧 maybe_offload 走 asyncio.to_thread(lambda) → lambda() 在 worker 线程里
    创建 coroutine → to_thread 拿回事件循环线程 → 没检查 iscoroutine(result) →
    coroutine 被 GC → RuntimeWarning: coroutine 'ChatHandler.handle_orchestrate'
    was never awaited。

    修: to_thread 返回后检查 inspect.iscoroutine(result), 是就 await。
    """
    import warnings
    from cli import tui_bridge

    monkeypatch.setattr(tui_bridge, "_session", _LoopThreadSession())

    class _AsyncMethod:
        async def do_work(self, task: str) -> str:
            await asyncio.sleep(0.01)
            return f"done: {task}"

    obj = _AsyncMethod()

    async def _run():
        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            # 模拟 enhanced_cli handler_map 的 lambda 包装模式
            result = await tui_bridge.maybe_offload(
                lambda: obj.do_work("orchestrate task")
            )
        return result

    result = asyncio.run(_run())
    assert result == "done: orchestrate task", (
        "lambda 包 async 方法: to_thread 拿回 coroutine 后必须 await, "
        "返回值正确透传"
    )


# ── 4. curses 选择器走 TUI 面板 ─────────────────────────────────────────────

class _PickSession:
    def __init__(self, value=1):
        self.value = value
        self.calls = []

    def on_loop_thread(self) -> bool:
        return False

    def pick_blocking(self, title, items, selected, cancel_value,
                      searchable=False):
        # P0-2: pick_blocking 多了 searchable kwarg; fake 必须吞下,
        # 否则 _tui_pick 的 except 吞掉 TypeError → 误降级 curses 老路径
        self.calls.append((title, list(items), selected, cancel_value, searchable))
        return self.value if self.value is not None else cancel_value


def test_curses_radiolist_uses_tui_panel(monkeypatch):
    from cli import curses_ui, tui_bridge

    sess = _PickSession(2)
    monkeypatch.setattr(tui_bridge, "_session", sess)
    idx = curses_ui.curses_radiolist("切进哪个会话？", ["a", "b", "c"], selected=0)
    assert idx == 2, "选中项要按 TUI 面板返回的下标"
    assert sess.calls and sess.calls[0][1] == ["a", "b", "c"], "选项要原样交给面板"


def test_curses_radiolist_on_loop_thread_cancels_without_hanging(monkeypatch):
    """事件循环线程里调用 (同步等会死锁) → 立刻当取消返回, 不能卡住。"""
    from cli import curses_ui, tui_bridge

    class _OnLoop(_LoopThreadSession):
        def pick_blocking(self, *a, **kw):  # pragma: no cover - 不该被调用
            raise AssertionError("循环线程里不能阻塞等弹窗")

    monkeypatch.setattr(tui_bridge, "_session", _OnLoop())
    assert curses_ui.curses_radiolist("t", ["a", "b"], selected=0, cancel_returns=-1) == -1


# ── 5. 聊天模式读 TUI 输入行 ────────────────────────────────────────────────

def test_chat_mode_reads_line_from_tui_queue(monkeypatch):
    """/chat 的同步 input 在 TUI 里会冻界面 —— 必须改读应用输入行。"""
    from cli import tui_bridge
    from cli.handlers.chat_handler import _read_chat_line

    class _ChatSession(_LoopThreadSession):
        async def next_line(self):
            return "你好"

    monkeypatch.setattr(tui_bridge, "_session", _ChatSession())
    assert asyncio.run(_read_chat_line(object())) == "你好"


# ── 6. /clear 在 TUI 里要真清日志 ──────────────────────────────────────────

def test_slash_clear_clears_tui_log(monkeypatch):
    """/clear 旧实现只 print "\\033c" —— 日志桥会剥掉控制序列, 用户敲了没反应。"""
    from cli import tui_bridge
    from cli.handlers.utility_handler import UtilityHandler

    class _Sess:
        def __init__(self):
            self.log_buffer = tui_bridge.LogBuffer()
            self.redrawn = False

        def request_redraw(self):
            self.redrawn = True

    sess = _Sess()
    sess.log_buffer.feed("hello\nworld\n")
    assert sess.log_buffer.line_count() > 0
    monkeypatch.setattr(tui_bridge, "_session", sess)

    UtilityHandler.__new__(UtilityHandler).handle_clear()
    assert sess.log_buffer.line_count() == 0, "TUI 下 /clear 必须真清空日志窗口"
    assert sess.redrawn, "清完要请求重绘"


# ── 7. ctrl+f 智能体面板: 直落子代理区 + 实时刷新 (2026-10-29) ──────────────

def _pub(bus, kind, sid, label="", task="", **data):
    from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind

    kinds = {
        "state": EventKind.STATE, "tool_start": EventKind.TOOL_START,
        "tool_end": EventKind.TOOL_END, "round": EventKind.ROUND,
    }
    n = len(bus.drain_recent(9999))
    bus.publish(AgentEvent(ts=float(n + 1), agent_sid=sid, agent_label=label,
                           agent_task=task, kind=kinds[kind], data=data))


def _fleet_text(sess):
    return "\n".join("".join(t for _, t in line) for line in (sess._fleet_lines or []))


def _fresh_bus(sess):
    """fleet 数据面是进程级单例 bus — 每个用例必须先清, 否则前一个用例的卡片会串场。"""
    bus = sess._fleet_bus
    bus.reset()
    return bus


def _seed_two_subagents(sess):
    _pub(sess._fleet_bus, "state", "sid-A", "analyze", "读代码", state="running")
    _pub(sess._fleet_bus, "state", "sid-B", "build", "写文档", state="running")


def test_ctrl_f_opens_sub_area_when_subagents_running():
    """用户问"怎么切换看子代理": ctrl+f 应直落子代理区, 不是主代理区。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        _fresh_bus(s)
        _seed_two_subagents(s)
        inp.send_text("\x06")            # ctrl+f
        await asyncio.sleep(0.4)
        seen["open"] = s._show_fleet_view
        seen["area"] = s._fleet_area
        seen["text"] = _fleet_text(s)

    _drive(s, steps)
    assert seen["open"] is True
    assert seen["area"] == "sub", "有子代理卡时应直落子代理区"
    assert "sid-A" in seen["text"] and "sid-B" in seen["text"]


def test_ctrl_f_falls_back_to_main_without_subagents():
    s = _session(True)
    seen = {}

    async def steps(inp):
        _fresh_bus(s)
        inp.send_text("\x06")
        await asyncio.sleep(0.4)
        seen["area"] = s._fleet_area

    _drive(s, steps)
    assert seen["area"] == "main", "没子代理时应落主代理区"


def test_fleet_default_area_prefers_orch_when_only_orch_cards():
    """只有编排伪 sid 卡 (还没起跑) → 编排区 (与执行期覆盖层同口径)。"""
    s = _session(True)
    bus = _fresh_bus(s)
    _pub(bus, "state", "orch:b1:t1", "orch", "收集竞品", state="pending",
         orch={"batch": "b1", "task_id": "t1", "description": "收集竞品"})
    assert s._fleet_default_area() == "orch"


def test_fleet_panel_refreshes_while_running_without_keypress():
    """执行中盯着面板看, 卡片要自己动 (旧实现只有按键才重渲染)。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        _fresh_bus(s)
        _seed_two_subagents(s)
        inp.send_text("\x06")
        await asyncio.sleep(0.4)
        before = _fleet_text(s)
        for i in range(3):
            _pub(s._fleet_bus, "tool_start", "sid-A", "analyze", "读代码",
                 tool="read_file", args=f"f{i}.py")
        await asyncio.sleep(1.0)          # 不按任何键
        after = _fleet_text(s)
        seen["changed"] = after != before
        seen["after"] = after

    _drive(s, steps)
    assert seen["changed"], "面板不按键也应跟着事件刷新"
    assert "read_file" in seen["after"], "应显示当前工具"


def test_ctrl_f_toggles_panel_closed_and_left_steps_area():
    s = _session(True)
    seen = {}

    async def steps(inp):
        _fresh_bus(s)
        _seed_two_subagents(s)
        inp.send_text("\x06")
        await asyncio.sleep(0.3)
        seen["area_open"] = s._fleet_area
        inp.send_text("\x1b[D")          # ← 回退区
        await asyncio.sleep(0.2)
        seen["area_left"] = s._fleet_area
        inp.send_text("\x06")            # ctrl+f 再按一次 → 收起
        await asyncio.sleep(0.3)
        seen["closed"] = not s._show_fleet_view

    _drive(s, steps)
    assert seen["area_open"] == "sub"
    assert seen["area_left"] == "main", "← 应能往回切区"
    assert seen["closed"] is True, "ctrl+f 应一键进出"


def test_chat_mode_exits_when_app_closed(monkeypatch):
    from cli import tui_bridge
    from cli.handlers.chat_handler import _read_chat_line

    class _Closed(_LoopThreadSession):
        async def next_line(self):
            return None

    monkeypatch.setattr(tui_bridge, "_session", _Closed())
    assert asyncio.run(_read_chat_line(object())) is None
