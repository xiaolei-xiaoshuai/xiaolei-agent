"""回归守卫 — 全屏 TUI 的「多选弹窗」+ async handler 里的同步选择器 (2026-11-02 用户现场)。

现场 (截图) 两条降级提示:
  1. `（全屏 TUI: 多选弹窗暂未支持 — 请用命令参数形式）` → `/plugin` 打开插件管理,
     用户按什么都改不了配置 (后面紧跟 `未做改动, 当前启用: ...`)。
     根因: `curses_checklist` 压根没有 TUI 替身, 直接打印"暂未支持"并把原选择返回。
  2. `（全屏 TUI: 交互弹窗不受支持 — 请用命令参数形式, 如 /model <名字>）`
     → `/mcp` (以及澄清选项 / 权限确认) 的选择器被拒。
     根因: `_tui_pick` 在**事件循环线程**里会被拒 (同步等会死锁)。`maybe_offload`
     只把 "调用 handler" 丢到 worker 线程 —— **async handler 的协程体仍在循环线程里跑**,
     因此它内部直接调的同步 curses 选择器照样落在循环线程上。

修法:
  * pt_app 新增多选面板 (`pick_multi_blocking` / SPACE 勾选 / ENTER 保存),
    `curses_checklist` 不再打印"暂未支持"。
  * 所有 async 调用点 (popups.select_option / mcp_picker.run_mcp_tui /
    task_handler.handle_plugin / handle_model add / chat_handler 的同步 input())
    统一 `await maybe_offload(...)`, 让同步 UI 落到 worker 线程 (UI 仍由循环线程画)。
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


def _session(persistent: bool = True):
    from cli.pt_app import PTInputSession
    return PTInputSession(_FakeCli(), persistent=persistent)


def _drive(session, steps, timeout: float = 8.0):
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


class _FakeTTY:
    """把真实流包装一下, 只把 isatty 改成 True (其余属性委托, 别让 rich 写失败)。"""

    def __init__(self, real):
        self._real = real

    def isatty(self) -> bool:
        return True

    def __getattr__(self, name):
        return getattr(self._real, name)


class _PanelSession:
    """假 TUI 会话: 记录 dispatch 到面板的调用, 直接给结果。"""

    def __init__(self, on_loop=False, value=1, multi_value=None):
        self.on_loop = on_loop
        self.value = value
        self.multi_value = multi_value
        self.calls = []
        self.multi_calls = []

    def on_loop_thread(self) -> bool:
        # 真实会话按"有没有 running loop 且是同一个 loop"判断 —— 主线程近似即可
        return bool(self.on_loop) and threading.current_thread() is threading.main_thread()

    def pick_blocking(self, title, items, selected, cancel_value, **kwargs):
        self.calls.append((title, list(items), selected, cancel_value,
                           threading.current_thread()))
        return self.value

    def pick_multi_blocking(self, title, items, selected, cancel_value, **kwargs):
        self.multi_calls.append((title, list(items), set(selected), set(cancel_value),
                                 threading.current_thread()))
        return self.multi_value if self.multi_value is not None else set(cancel_value)


# ── 1. 多选: curses_checklist 走 TUI 勾选面板 ────────────────────────────────

def test_curses_checklist_uses_tui_multi_panel(monkeypatch, capsys):
    from cli import curses_ui, tui_bridge

    sess = _PanelSession(multi_value={0, 2})
    monkeypatch.setattr(tui_bridge, "_session", sess)
    got = curses_ui.curses_checklist("🔌 插件管理", ["a", "b", "c"], {0})
    assert got == {0, 2}, f"勾选结果要原样返回, 实际 {got}"
    assert sess.multi_calls and sess.multi_calls[0][1] == ["a", "b", "c"]
    assert sess.multi_calls[0][2] == {0}, "初始勾选要交给面板"
    assert "暂未支持" not in capsys.readouterr().out


def test_curses_checklist_cancel_keeps_original_selection(monkeypatch, capsys):
    """取消 = 未改动 (调用方靠它打印 `未做改动`), 不能把选择清空。"""
    from cli import curses_ui, tui_bridge

    sess = _PanelSession(multi_value=None)      # 面板取消 → 回 cancel_value
    monkeypatch.setattr(tui_bridge, "_session", sess)
    got = curses_ui.curses_checklist("t", ["a", "b"], {1}, cancel_returns={1})
    assert got == {1}


def test_curses_checklist_on_loop_thread_returns_unchanged_without_hanging(monkeypatch):
    """兜底: 万一又有人在循环线程里开多选, 立即返回原选择, 绝不阻塞冻界面。"""
    from cli import curses_ui, tui_bridge

    sess = _PanelSession(on_loop=True)
    monkeypatch.setattr(tui_bridge, "_session", sess)
    assert curses_ui.curses_checklist("t", ["a", "b"], {0}, cancel_returns={0}) == {0}
    assert not sess.multi_calls, "循环线程里不能阻塞等弹窗"


def test_no_more_unsupported_multiselect_message():
    """源码级守卫: 旧提示语不许回来 (它等于"功能不做")。"""
    src = (PROJECT_ROOT / "cli" / "curses_ui.py").read_text(encoding="utf-8")
    assert '多选弹窗暂未支持 — 请用命令参数形式）")' not in src
    assert "pick_multi_blocking" in src


# ── 2. 真按键驱动: 多选面板 SPACE 勾选 / ENTER 保存 / ESC 取消 ───────────────

def _open_multi(session, items, chosen, cancel):
    """在 worker 线程里开多选面板 (与 curses 选择器真实调用线程一致)。"""
    return asyncio.ensure_future(asyncio.to_thread(
        session.pick_multi_blocking, "选插件", items, chosen, cancel))


def test_pick_panel_multi_space_toggles_and_enter_saves():
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_multi(s, ["a", "b", "c"], {0}, {0})
        await asyncio.sleep(0.2)
        assert s._show_pick_panel is True, "调用方阻塞等时面板必须已经打开"
        inp.send_text("\x1b[B")          # ↓ → 光标到 b
        await asyncio.sleep(0.15)
        inp.send_text(" ")               # SPACE 勾上 b
        await asyncio.sleep(0.15)
        seen["lines"] = s._render_pick_panel()
        inp.send_text(" ")               # SPACE 取消 b (再按一次)
        await asyncio.sleep(0.15)
        inp.send_text("\x1b[B")          # ↓ → 光标到 c
        await asyncio.sleep(0.1)
        inp.send_text(" ")               # 勾上 c
        await asyncio.sleep(0.15)
        inp.send_text("\r")              # ENTER 保存
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    text = " ".join(
        "".join(getattr(seg, "value", str(seg)) if not isinstance(seg, tuple) else seg[1]
                for seg in line) if isinstance(line, list) else str(line)
        for line in seen["lines"])
    assert "[✓]" in text and "[ ]" in text, f"多选行必须有勾选框: {text!r}"
    assert seen["result"] == [0, 2], f"SPACE 应可反复切换, 实际 {seen['result']}"


def test_pick_panel_multi_escape_returns_original_selection():
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = _open_multi(s, ["a", "b", "c"], {1}, {1})
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B")
        await asyncio.sleep(0.1)
        inp.send_text(" ")               # 勾上 c 后又 ESC 取消
        await asyncio.sleep(0.15)
        inp.send_text("\x1b")
        await asyncio.sleep(0.2)
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["result"] == [1], f"ESC = 取消, 必须回原选择, 实际 {seen['result']}"


def test_pick_panel_single_still_returns_index():
    """对照组: 单选面板语义不能被多选改造带跑偏。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = asyncio.ensure_future(asyncio.to_thread(
            s.pick_blocking, "选一个", ["a", "b", "c"], 0, -1))
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[B")
        await asyncio.sleep(0.15)
        inp.send_text("\r")
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["result"] == 1


# ── 3. async 调用点必须把同步弹窗丢到 worker 线程 ───────────────────────────

def test_select_option_offloads_picker_in_tui(monkeypatch):
    """澄清选项 / 权限确认 (/orchestrate 等) 走同一条 select_option。"""
    import cli.popups as popups
    from cli import tui_bridge

    sess = _PanelSession(on_loop=True, value=1)
    monkeypatch.setattr(tui_bridge, "_session", sess)
    monkeypatch.setattr(popups.sys, "stdin", _FakeTTY(popups.sys.stdin))
    monkeypatch.setattr(popups.sys, "stdout", _FakeTTY(popups.sys.stdout))

    picked = asyncio.run(popups.select_option("选哪个", ["甲", "乙"]))
    # P0-3 迁移: select_option 返 PickedOption, str(picked) == 老 label (红线③)
    assert str(picked) == "乙"
    assert sess.calls, "必须走 TUI 选择器"
    assert sess.calls[0][4] is not threading.main_thread(), \
        "async handler 里同步弹窗必须落到 worker 线程, 否则会被拒"


def test_mcp_tui_offloads_single_select(monkeypatch):
    """/mcp 的两级面板: 一级/二级都必须走 worker 线程。"""
    import cli.mcp_picker as mcp_picker
    from cli import tui_bridge

    sess = _PanelSession(on_loop=True, value=None)   # 一级 ESC 退出
    monkeypatch.setattr(tui_bridge, "_session", sess)
    monkeypatch.setattr(mcp_picker.sys, "stdin", _FakeTTY(mcp_picker.sys.stdin))
    monkeypatch.setattr(mcp_picker.sys, "stdout", _FakeTTY(mcp_picker.sys.stdout))

    async def _rows():
        return [{"name": "x", "status": "已连接", "label": "x  [已连接]", "command": ""}]

    monkeypatch.setattr(mcp_picker, "_collect_rows", _rows)
    asyncio.run(mcp_picker.run_mcp_tui(None))
    assert sess.calls, "一级面板必须打开"
    assert sess.calls[0][4] is not threading.main_thread()


def test_handle_plugin_offloads_multiselect(monkeypatch):
    """/plugin → 多选弹窗必须在 worker 线程里开 (否则又是"暂未支持")。"""
    import cli.plugin_picker as plugin_picker
    from cli import tui_bridge
    from cli.command_parser import ParsedCommand
    from cli.handlers.task_handler import TaskHandler

    sess = _PanelSession(on_loop=True)
    monkeypatch.setattr(tui_bridge, "_session", sess)
    seen = {}

    def _fake_picker():
        seen["thread"] = threading.current_thread()
        return False

    monkeypatch.setattr(plugin_picker, "show_plugin_picker", _fake_picker)
    obj = TaskHandler.__new__(TaskHandler)
    cmd = ParsedCommand()
    cmd.action = ""
    cmd.remaining = ""
    asyncio.run(TaskHandler.handle_plugin(obj, cmd))
    assert seen["thread"] is not threading.main_thread()


def test_handle_model_add_offloads_inputs(monkeypatch):
    """/model add 里是一串同步 input(): 全屏 TUI 必须丢线程等输入行。"""
    import cli.model_picker as model_picker
    from cli import tui_bridge
    from cli.command_parser import ParsedCommand
    from cli.handlers.task_handler import TaskHandler

    sess = _PanelSession(on_loop=True)
    monkeypatch.setattr(tui_bridge, "_session", sess)
    seen = {}

    def _fake_add():
        seen["thread"] = threading.current_thread()

    monkeypatch.setattr(model_picker, "_launch_add_provider", _fake_add)
    obj = TaskHandler.__new__(TaskHandler)
    cmd = ParsedCommand()
    cmd.action = "add"
    cmd.remaining = ""
    asyncio.run(TaskHandler.handle_model(obj, cmd))
    assert seen["thread"] is not threading.main_thread()
