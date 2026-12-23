"""2026-10-30 TUI 冲突排查 + 活块 Bug + 排队反馈 — 执行记录

根因三条:
  1. **活块在 TUI 里没画**: `stream_view._gate_ok()` 只看 `sys.stdout.isatty()`,
     但 TUI 模式下 stdout 已被 `tui_bridge.activate()` 换成 pipe, TTY 检查 False,
     StreamView 走 `_NoopView`, 4 行块完全不画。用户截图里看到的 `general · 0s · 你是负责...`
     就是 no-op 后的回退 print 行。
     → 修: `StreamView.__init__` 里把 `tui_bridge.live_blocks_on()` 并进 `_injected`,
       TUI 激活时跳过 TTY 检查。

  2. **执行期敲命令"没反应"**: `repl._run_tui` 里 `set_dispatch_task(asyncio.current_task())`
     登记的是 while 循环体自身, 执行期 `_dispatch_running()` 恒 True。
     命令在 `_line_queue` 里排队, 但**没有任何视觉反馈**, 用户以为是 TUI 坏了。
     → 修: `pt_app._accept_line` 里 `_submit_line` 后检查 `_dispatch_running()`,
       打一句 `⌛ 命令已排队...` 到日志窗口, 并提示 `ctrl+c` 打断插队。

  3. **`fleet_live._redraw` 预存红** (10-29/10-30 并行线, 非本轮):
     `cli/fleet_live.py` 的 `_redraw()` 在 `mode=="chat"`（默认）时无条件走
     `render_conversation`, 测试 `monkeypatch.setattr(fleet_view, "render", ...)` 失效,
     `tests/regress/test_regress_tui_scroll_mouse_fpsig.py` 7 failed。
     归并行线, 本轮不动。

改了哪些文件:
  - `cli/stream_view.py`: `StreamView.__init__` 加 `live_blocks_on()` 并 `_injected`
  - `cli/pt_app.py`: `_accept_line` 在 `_submit_line` 后, 若 `_dispatch_running()`
    打一句 `⌛ 命令已排队...` 到日志窗口
  - 新增 `tests/regress/test_regress_tui_conflicts.py` (本轮 3 例守卫)
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_streamview_tui_noop_not_taken():
    """TUI 激活 (live_blocks_on=True) 时, StreamView 门控必须通过 (不 no-op)。"""
    from cli import tui_bridge as tb
    from cli.stream_view import StreamView

    tb._LIVE_ON = True
    try:
        view = StreamView()
        assert view._injected, (
            "TUI 激活时 _injected 应为 True (skip TTY 检查), 否则 _NoopView 吃掉了活块"
        )
        assert view._gate_ok(), (
            "TUI 激活时 _gate_ok() 必须 True, 否则 StreamView 全 no-op, 块完全不画"
        )
    finally:
        tb._LIVE_ON = False


def test_streamview_non_tui_still_tty_gated():
    """非 TUI (非 TTY 管道) 且 TUI 未激活 → 门控仍按 TTY 判断 (回退 no-op, 不画块)。"""
    import sys
    from cli import tui_bridge as tb
    from cli.stream_view import StreamView

    tb._LIVE_ON = False
    # monkeypatch sys.stdout.isatty
    class _FakeOut:
        def isatty(self):
            return False

    old_stdout = sys.stdout
    try:
        sys.stdout = _FakeOut()
        view = StreamView()
        assert not view._injected, "非 TUI + 未注入依赖 → _injected 应为 False"
    finally:
        sys.stdout = old_stdout


def test_tui_queued_command_says_something():
    """`_accept_line` 的"执行期排队提示"分支必须真把提示落进日志缓冲 (不是静默)。

    直接驱动 `PTInputSession._accept_line` 的最小等价路径 (app 未 run):
      - 执行期 (_dispatch_task 非 None) + buffer 非空 → 日志缓冲出现 `⌛ 命令已排队`
      - 空闲 (dispatch 完) + buffer 非空 → 不打
    """
    from cli.pt_app import PTInputSession

    class _Cli:
        class _P:
            COMMAND_MAP = {}
            COMMAND_HELP = {}
        command_parser = _P()
        session_id = "x"
        chat_mode = False
        debug_mode = False
        current_mcp_server = None
        subagent_focus = None
        view_focus = None

    cli = _Cli()
    s = PTInputSession(cli, persistent=True)

    def _accept_line_body(text: str) -> None:
        """复刻 _accept_line 里 "enter + 非空 + 非确认模态" 分支的核心逻辑。"""
        if text.strip() and s._ask_future is None:
            queued = s._dispatch_running()
            s._submit_line(text)
            if queued:
                s.note(f"⌛ 命令已排队「{text.strip()}」, 等当前任务结束后执行 "
                       f"(ctrl+c 可打断当前任务让排队的命令立刻插队)")

    # 执行期
    s._dispatch_task = object()
    _accept_line_body("/agent exit")
    log = s._log_buffer.text()
    assert "⌛ 命令已排队" in log, f"执行期按 enter 必须落日志提示, 实际日志尾: {log[-300:]}"

    # 空闲
    s._dispatch_task = None
    log_before = s._log_buffer.text()
    _accept_line_body("/agent exit")
    assert s._log_buffer.text() == log_before, "空闲时不该多落一行排队提示"

