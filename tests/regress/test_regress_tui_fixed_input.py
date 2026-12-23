"""回归守卫 — 全屏 TUI 固定输入框 (2026-10-29, 对标 OpenCode)。

背景:
    旧实现 `Application(full_screen=False)` + 回车即 `app.exit()` —— 输入框不是
    "固定在屏幕某个位置", 而是"命令输出打完之后重新出现在最后一行";
    执行期间没有输入框, 长输出还会把它顶出可视区。

    新实现 (OpenCode `internal/tui` 同款): 常驻整屏 app,
    `HSplit([日志窗口, 面板, 状态行, 输入行])`, 回车只清空 buffer 并把这行塞进
    队列, app 不退出; stdout 经 cli.tui_bridge 收进上方日志区 (可滚动)。

覆盖:
  1. persistent=True → full_screen + 4 段布局 (日志区在最上, 输入行在最下)
  2. persistent=False → 老的内联 3 段布局不变 (回归)
  3. LogBuffer: `\\r` 原地重写 / `\\n` 分行 / SGR 保留 / 光标移动序列丢弃
  4. 真按键驱动: 回车提交到队列且 app 不退出; 再按 C-d 才结束 (None)
  5. ask(): 确认模态复用输入行 (回答 resolve 成 True/False)
"""
import asyncio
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


def _session(persistent: bool):
    from cli.pt_app import PTInputSession
    return PTInputSession(_FakeCli(), persistent=persistent)


# ── 1/2. 布局 ───────────────────────────────────────────────────────────────

def test_persistent_layout_pins_input_at_bottom():
    s = _session(True)
    assert s._app.full_screen is True, "全屏 TUI 必须进 alt screen"
    assert s._log_window is not None, "缺日志窗口"
    children = s._layout.container.children
    assert len(children) == 5, (
        f"应为 [日志, 面板, 分隔线, 输入, 状态], 实际 {len(children)} 段")
    assert children[0] is s._log_window, "日志窗口必须在最上方"
    assert children[1] is s._panel_window, "面板应紧贴输入区上方"
    assert children[2] is s._rule_window, "分隔线应在输入行正上方"
    assert children[3] is s._input_window, "输入行必须钉在状态栏之上"
    assert children[4] is s._status_window, "两行状态栏必须在最底部"


def test_inline_mode_layout_unchanged():
    s = _session(False)
    assert s._app.full_screen is False, "老路径必须还是内联模式"
    assert s._log_window is None
    assert len(s._layout.container.children) == 3, "内联模式布局不能被改动"


# ── 3. 行缓冲语义 ───────────────────────────────────────────────────────────

def test_log_buffer_cr_rewrites_same_line():
    """spinner / StreamView 活动线靠 `\\r` 原地重写: 只保留最后一帧。"""
    from cli.tui_bridge import LogBuffer
    b = LogBuffer()
    b.feed("⠋ 思考中")
    assert b.line_count() == 1
    b.feed("\r⠙ 思考中")
    b.feed("\n")
    assert b.text() == "⠙ 思考中", f"应只剩最后一帧, 实际 {b.text()!r}"


def test_log_buffer_splits_newlines_and_keeps_sgr():
    from cli.tui_bridge import LogBuffer
    b = LogBuffer()
    b.feed("\x1b[31m红\x1b[0m\n第二行\n")
    lines = [b.raw_line(i) for i in range(b.line_count())]
    assert lines[0] == "\x1b[31m红\x1b[0m", "SGR 颜色必须保留"
    assert lines[1] == "第二行"


def test_log_buffer_strips_cursor_moves():
    """Rich Live 的 `\\x1b[1A` / `\\x1b[2K` 在行缓冲里没有意义, 必须丢掉。"""
    from cli.tui_bridge import LogBuffer
    b = LogBuffer()
    b.feed("\x1b[1A\x1b[2K进度 50%\n")
    assert b.text() == "进度 50%", f"光标移动序列未剥离: {b.text()!r}"


def test_log_buffer_scroll_anchor_on_append():
    """用户正上翻历史时, 新落定的行不能把视图顶跑。"""
    s = _session(True)
    for i in range(30):
        s._log_buffer.feed(f"line {i}\n")
    s._log_control.scroll_back = 5
    s._log_buffer.feed("new line\n")
    assert s._log_control.scroll_back == 6


# ── 4. 真按键驱动 (prompt_toolkit pipe input) ───────────────────────────────

def _drive(session, keys: str, timeout: float = 3.0):
    """跑一会常驻 app, 喂 keys, 返回 (取到的行, 取到时 app 是否已退出)。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def _run():
        with create_pipe_input() as inp:
            session._app.input = inp
            session._app.output = DummyOutput()
            task = asyncio.create_task(session.run_persistent())
            await asyncio.sleep(0.05)
            inp.send_text(keys)
            try:
                line = await asyncio.wait_for(session.next_line(), timeout)
                return line, session._closed
            finally:
                session.close()
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    return asyncio.run(_run())


def test_enter_submits_line_without_exiting_app():
    s = _session(True)
    line, closed = _drive(s, "hello\r")
    assert line == "hello", f"回车应把整行提交给队列, 实际 {line!r}"
    assert closed is False, "回车不能让常驻 app 退出"


def test_ctrl_d_closes_session():
    s = _session(True)
    line, _closed = _drive(s, "\x04")
    assert line is None, "C-d 应结束会话 (next_line 收到 None)"


def test_log_control_renders_only_visible_window():
    """几千行也只渲染可视窗口 (否则每帧拍平全量 → 卡)。"""
    from cli.tui_bridge import LogBuffer, LogControl
    b = LogBuffer()
    for i in range(200):
        b.feed(f"line {i}\n")
    ctl = LogControl(b)
    content = ctl.create_content(80, 10)
    assert content.line_count == 10
    assert content.get_line(0)[0][1] == "line 190", "窗口应贴住底部"
    # 上翻 5 行 → 窗口整体上移
    ctl.scroll_back = 5
    content2 = ctl.create_content(80, 10)
    assert content2.get_line(0)[0][1] == "line 185"


def test_bridge_swaps_stdout_and_logging_handler():
    """stdout/日志 handler 都必须改道, 否则 alt screen 会被真实终端写入写花。"""
    import logging
    from cli import tui_bridge

    s = _session(True)
    handler = logging.StreamHandler(sys.stderr)
    logging.getLogger("tui-bridge-test").addHandler(handler)
    logging.getLogger("tui-bridge-test").setLevel(logging.WARNING)
    orig_out = sys.stdout

    tui_bridge.activate(s)
    try:
        assert sys.stdout is not orig_out
        assert handler.stream is tui_bridge._bridge_err, "日志 handler 未重绑到桥"
        print("路由测试")
        assert "路由测试" in s.log_buffer.text()
    finally:
        tui_bridge.deactivate()
        logging.getLogger("tui-bridge-test").removeHandler(handler)

    assert sys.stdout is orig_out, "退出后必须还回真实 stdout"


# ── 5. 确认弹窗 (2026-11-11 面板化: ask() 开「是/否」选择面板) ────────────
def _ask_drive(s, keys_seq, default=None):
    """跑常驻 app, 启动 ask() 后按 keys_seq 逐段喂键, 返回 ask() 的结果。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def _run():
        with create_pipe_input() as inp:
            s._app.input = inp
            s._app.output = DummyOutput()
            task = asyncio.create_task(s.run_persistent())
            await asyncio.sleep(0.05)
            answer_task = asyncio.create_task(s.ask("确认?", default=default))
            for keys in keys_seq:
                await asyncio.sleep(0.1)   # 面板已开/上一键已被处理
                inp.send_text(keys)
            try:
                return await asyncio.wait_for(answer_task, 3)
            finally:
                s.close()
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    return asyncio.run(_run())


def test_ask_panel_up_enter_selects_yes():
    """default=False → 光标起在「否」; 上移到「是」+ 回车 → True。

    旧口径是喂 "y\\r" 进输入行 (文本回路); 面板化后输入行不再是确认面 —
    断言键位驱动选择面板 (默认光标在「否」上, ↑ 到「是」再 ⏎)。
    """
    s = _session(True)
    assert _ask_drive(s, ["\x1b[A", "\r"], default=False) is True


def test_ask_panel_enter_keeps_default():
    """每个 drive 用独立 session (drive 结束时 close 会把 session 关死)。"""
    # default=True → 光标起在「是」, 直接回车 = True
    assert _ask_drive(_session(True), ["\r"], default=True) is True
    # default=False → 光标起在「否」, 直接回车 = False
    assert _ask_drive(_session(True), ["\r"], default=False) is False


def test_ask_panel_esc_cancels():
    """ESC = 取消 → None (面板关闭语义, 不是"按默认值")。"""
    s = _session(True)
    assert _ask_drive(s, ["\x1b"], default=True) is None


def test_ask_resolves_from_input_line():
    """全屏模式下 pt_confirm 走同一个 app (不再开第二个 PromptSession)。

    2026-11-11 面板化: ask() 开「是/否」选择面板, 键位驱动见上方
    三个 test_ask_panel_* 用例; 本例锁默认光标起在「是」(default=True) 时
    ↓ 移到「否」+ 回车 = False (反向真值表)。
    """
    s = _session(True)
    assert _ask_drive(s, ["\x1b[B", "\r"], default=True) is False


# ── 6. 整屏渲染: 日志在上, 状态/输入钉在最底 (真渲染 + 最小 ANSI 回放) ─────

class _CapWriter:
    """Vt100_Output 的最小 stdout (devnull 尺寸固定 80x24, 不受测试终端影响)。"""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self):
        self.buf = []

    def write(self, s):
        self.buf.append(s)

    def flush(self):
        pass

    def isatty(self):
        return True

    def fileno(self):
        return 1


def _screen_text(screen, rows: int = 24, cols: int = 80):
    """把 Renderer 的最终 Screen 摊成每行文本 (宽字符占位格是空 Char, 跳过)。"""
    out = []
    for y in range(rows):
        row = screen.data_buffer.get(y) or {}
        out.append("".join(
            (row[x].char or "") if x in row else " " for x in range(cols)
        ).rstrip())
    return out


def test_full_screen_render_pins_chrome_at_bottom():
    """80x24 实渲染: 日志贴顶, 底 4 行 = 分隔线 / '> '输入 / 两行状态栏。

    断言读 `app.renderer.last_rendered_screen` (渲染器真实产物) — 早期版本
    回放 ANSI 字节, 但 prompt_toolkit 用相对光标移动 + 关自动换行, 回放器
    一行之差就会把两次重绘叠在一起 (误报)。
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    s = _session(True)
    cap = _CapWriter()
    out = Vt100_Output(cap, lambda: Size(rows=24, columns=80), term="xterm-256color")
    holder = {}

    async def _run():
        with create_pipe_input() as inp:
            app = Application(layout=s._layout, style=s._style,
                              key_bindings=s._bindings, full_screen=True,
                              input=inp, output=out)
            s._app = app
            s._loop = asyncio.get_running_loop()
            task = asyncio.create_task(s.run_persistent())
            await asyncio.sleep(0.05)
            for i in range(4):
                s.note(f"log line {i}")
            await asyncio.sleep(0.25)
            holder["rows"] = _screen_text(app.renderer.last_rendered_screen)
            s.close()
            task.cancel()
            try:
                await task
            except BaseException:
                pass

    asyncio.run(_run())
    rows = holder["rows"]
    assert rows[0].strip() == "log line 0", f"日志应贴顶: {rows[0]!r}"
    assert rows[3].strip() == "log line 3", f"第 4 行应是日志: {rows[3]!r}"
    # 底 4 行: 分隔线 (20) / 输入 (21) / 状态两行 (22, 23)
    assert rows[20].startswith("─"), f"输入框上方应有分隔线: {rows[20]!r}"
    assert rows[21].startswith(">"), f"输入行应以 '> ' 开头: {rows[21]!r}"
    assert "Model:" in rows[22], f"状态栏第一行应显示模型等上下文: {rows[22]!r}"
    assert rows[23].startswith("▶▶"), f"状态栏第二行应是运行态: {rows[23]!r}"


# ── 7. 底栏 chrome: 分隔线 / 状态栏排版 (宽字符对齐 + 放不下就降级) ─────────

def test_render_shows_session_title_embedded_in_rule():
    """真渲染: 有标题时分隔线右端嵌标题 (截图里 "── 会话标题 ─" 那一条)。

    这里不启采集线程 (start_chrome 只在 run_persistent 里), 直接注入快照,
    保证渲染面只读快照、不依赖 git / 模型等外部状态。
    """
    from cli.tui_chrome import ChromeInfo
    from prompt_toolkit.application import Application
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    s = _session(True)
    s._chrome_info = ChromeInfo(title="美化界面修复", model="m", ctx="1k", branch="main")
    cap = _CapWriter()
    out = Vt100_Output(cap, lambda: Size(rows=24, columns=80), term="xterm-256color")
    holder = {}

    async def _run():
        with create_pipe_input() as inp:
            app = Application(layout=s._layout, style=s._style,
                              key_bindings=s._bindings, full_screen=True,
                              input=inp, output=out)
            s._app = app
            s._loop = asyncio.get_running_loop()
            task = asyncio.create_task(app.run_async())
            await asyncio.sleep(0.2)
            holder["rows"] = _screen_text(app.renderer.last_rendered_screen)
            s.close()
            task.cancel()
            try:
                await task
            except BaseException:
                pass

    asyncio.run(_run())
    rows = holder["rows"]
    assert "美化界面修复" in rows[20], f"标题应嵌在分隔线里: {rows[20]!r}"
    assert rows[20].rstrip().endswith("─"), f"标题右侧应留一个 ─: {rows[20]!r}"
    assert "main" in rows[22], f"状态栏应显示分支: {rows[22]!r}"


def _flat(segs) -> str:
    return "".join(t for _, t in segs)


def _width(text: str) -> int:
    from prompt_toolkit.utils import get_cwidth
    return get_cwidth(text)


def test_rule_line_embeds_title_flush_right():
    from cli.tui_chrome import rule_line
    segs = rule_line(60, "美化界面修复")
    text = _flat(segs)
    assert _width(text) == 60, f"分隔线必须正好占满宽度: {_width(text)}"
    assert text.endswith(" 美化界面修复 ─"), f"标题应贴右端: {text!r}"


def test_rule_line_degrades_to_plain_rule():
    """窄屏 / 标题过长 → 退化成纯分隔线, 不留残字。"""
    from cli.tui_chrome import rule_line
    text = _flat(rule_line(20, "一个非常非常长的会话标题会把整行吃光"))
    assert set(text) == {"─"}, f"应退化为纯分隔线: {text!r}"
    assert _width(text) == 20


def test_rule_line_shows_ask_question_instead_of_title():
    from cli.tui_chrome import rule_line
    text = _flat(rule_line(60, "会话标题", ask="覆盖 config.yml?"))
    assert "覆盖 config.yml?" in text
    assert "会话标题" not in text, "确认态应优先显示问题"


def test_status_lines_right_align_hint_and_drop_on_narrow():
    from cli.tui_chrome import ChromeInfo, status_lines
    info = ChromeInfo(model="agnes-3.0-flash", ctx="1.2k", branch="main",
                      changes="3", mode="默认", runtime="思考1s·工具2次")
    wide = status_lines(80, info, right1="HINT", right2="sid")
    l1, l2 = _flat(wide[0]), _flat(wide[1])
    assert "Model: agnes-3.0-flash" in l1 and "Ctx: 1.2k" in l1
    assert "⎇ main" in l1 and "±3" in l1
    assert l1.endswith("HINT"), f"提示应右对齐: {l1!r}"
    assert l2.startswith("▶▶ 默认"), f"第二行应是模式+运行态: {l2!r}"
    assert l2.endswith("sid")

    narrow = status_lines(20, info, right1="HINT")
    assert "HINT" not in _flat(narrow[0]), "放不下时提示整段丢弃, 不挤数据"


def test_status_lines_scroll_note_replaces_right_text():
    from cli.tui_chrome import ChromeInfo, status_lines
    lines = status_lines(80, ChromeInfo(mode="默认"), right2="sid",
                         scroll_note="↑ 已上翻 12 行")
    text = _flat(lines[1])
    assert "已上翻 12 行" in text and "sid" not in text


def test_chrome_collector_survives_no_data(tmp_path):
    """缺 git / 缺标题 / 缺 chat_history 都不能炸, 且不写生产目录。"""
    from cli.tui_chrome import ChromeCollector
    from cli import confirm_tier

    # Reset tier to ensure test isolation
    confirm_tier.set_tier(0)

    class _Bare:
        session_id = "deadbeef"

    c = ChromeCollector(_Bare(), repo_dir=str(tmp_path))
    c.refresh(slow=True)
    info = c.snapshot()
    # Default tier is T0 = 规划模式
    assert info.mode == "规划模式"
    assert info.branch == "", "非 git 目录应留空而不是残留脏值"


def test_compact_runtime_drops_all_zero_segments():
    """空闲时状态段全是 0 → 只显示"就绪", 不占视觉。"""
    from cli.tui_chrome import compact_runtime
    assert compact_runtime(
        "思考0s·工具0次·成功0/失败0·子代理无·轮次0/-") == "就绪"
    # 有真实活动时只裁零段, 保留非零段
    got = compact_runtime("思考3.2s·工具0次·成功0/失败0·子代理无·轮次1/10")
    assert got == "思考3.2s · 轮次1/10", got
    # 解析不了 (空段 / 格式变化) 就原样返回, 不做半截裁剪
    weird = "自定义状态· "
    assert compact_runtime(weird) == weird


def test_title_falls_back_to_first_user_line():
    from cli.tui_chrome import ChromeCollector

    class _Cli:
        session_id = "nosuchsession"
        chat_history = [
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "把 REPL 输入框改成固定的 TUI\n第二行需求"},
        ]

    c = ChromeCollector(_Cli())
    assert c._title() == "把 REPL 输入框改成固定的 TUI"

# ── 输入框动态换行 (2026-11-30, 用户现场: 长拖入内容一行放不下被截断) ────────

def test_input_window_supports_multiline_wrap():
    """全屏 TUI 输入行应支持长文本折行显示 (而非水平截断), 高度随内容动态增长。

    背景: 旧实现 Window(..., height=1) 写死 1 行, 长命令/拖入的任务描述
    被水平截断, 用户看不全 (2026-11-30 现场)。修法: wrap_lines=True +
    height=Dimension(min=1, max=8) + dont_extend_height=True ——
    HSplit 填充循环不会把空输入撑到 max=8, 内容折行后才按行数增长,
    日志区 weight=1 吃剩余。
    """
    s = _session(True)
    w = s._input_window
    # wrap_lines 是 FilterOrBool (callable 求值), 不能直接用 .wrap_lines() 前的属性
    from prompt_toolkit.filters import to_filter
    assert bool(to_filter(w.wrap_lines)()) is True, "输入窗口必须开启 wrap_lines"
    # height 不能再是裸 int 1 (会被 HSplit 锁死成单行), 得是可增长的 Dimension
    assert not (isinstance(w.height, int) and w.height == 1), "高度不能写死 1"
    assert hasattr(w, "height") and w.height is not None
    # dont_extend_height: HSplit 填充循环不把窗口撑到 max, 空/短输入只占 1 行
    assert bool(to_filter(w.dont_extend_height)()) is True, \
        "必须开启 dont_extend_height, 否则空输入也会撑到 max=8 把分隔线顶上移"


def test_input_prefix_continuation_rows_indented():
    """wrap_count>0 (折行后的第 2/3... 行) 给缩进而非再画一遍 '> ' 前缀。"""
    s = _session(True)
    # 直接调 Window 上存的 get_line_prefix (闭包 _input_prefix)
    prefix_fn = s._input_window.get_line_prefix
    first = prefix_fn(0, 0)
    cont = prefix_fn(0, 1)
    from prompt_toolkit.formatted_text import fragment_list_to_text
    assert fragment_list_to_text(first).startswith("> ") or fragment_list_to_text(first) == "? " or "✎" in fragment_list_to_text(first)
    # 续行: 缩进 2 空格, 不重复 "> "
    assert fragment_list_to_text(cont) == "  ", f"续行应是 2 空格缩进, 实得 {fragment_list_to_text(cont)!r}"
