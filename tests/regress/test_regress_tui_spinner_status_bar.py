"""回归守卫 — 全屏 TUI 里 spinner 不许再画原始 `\\r` 帧 (2026-10-30)。

用户现场 (原话): 「为什么在我的输入框里面它还在思考?」
截图逐行: `────` 分隔线 / `  ⋮ Thinking…  35.5s  ·  esc to interrupt` /
`Model: agnes-2.5-flash │ Ctx: 0 │ ⎇ …` / `▶ think · 工具5次 · …`
—— spinner 那行**正好占着输入行的位置**, `> ` 提示符被顶掉。

根因: 那行是 `core/ui/spinner.py::shimmer_spinner` 往 stdout 写的 `\\r` 帧
(`\\r` + 80 空格清行), 属于"没有固定输入框的时代"的做法。全屏 TUI 里:
  1. 它是重复信息 —— 底栏状态行本来就有 `工具N次 / 成功a/失败b`;
  2. 它写的是"当前光标行", 而全屏 app 渲染后光标就在输入行 → 帧糊在输入框上;
  3. `esc to interrupt` 是假键位 (TUI 里 esc 只关面板, 真键是 ctrl+c)。

修法 (两道):
  A. `core.ui.spinner`: stdout 带 `tui_bridge = True` 标记时**跳过所有帧写屏**
     (计数 `active_count()` 照旧维护 —— StreamView 靠它停写屏防撕裂), 帧内容
     改为 `activity()` 暴露给底栏; 每帧重取 `sys.stdout` (桥可能中途装上/卸下)。
  B. `cli/tui_chrome`: 状态行第二行加 `⏳ Thinking 4.2s`, 底栏采集线程每 0.5s
     读一次 `activity()` (纯内存, 红线: 渲染路径不读盘/不跑子进程)。

断言面:
  1. TUI 流 → spinner 一个字节都不写; 计数/活动快照照常有
  2. 普通流 (非交互 `python cli.py 任务`) → 老行为不变 (`\\r` 帧 + esc 提示)
  3. 端到端: 桥接缓冲里**永不出现** `Thinking…` / `esc to interrupt`
  4. 状态行必须显示 `⏳ …`, 且空闲才显示"就绪"
  5. 执行中底栏右端提示 `ctrl+c 中断` (替代那行假 `esc to interrupt`)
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
        COMMAND_MAP = {"/help": None}
        COMMAND_HELP = {"/help": "show help"}
        think_mode = True

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


class _QuietStream:
    """TUI 输出桥的等价物 —— 只有 `tui_bridge = True` 这个标记。"""

    tui_bridge = True

    def __init__(self):
        self.writes = []

    def write(self, s):
        self.writes.append(s)
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return True

    @property
    def text(self):
        return "".join(self.writes)


class _PlainStream:
    """普通终端流 (非交互模式) —— 没有 tui_bridge 标记。"""

    def __init__(self):
        self.writes = []

    def write(self, s):
        self.writes.append(s)
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return True

    @property
    def text(self):
        return "".join(self.writes)


def _spin_for(seconds: float = 0.25):
    """跑一个真 spinner 一小会 (run 完 context 就退出)。"""
    from core.ui.spinner import shimmer_spinner

    async def _run():
        async with shimmer_spinner("Thinking…"):
            await asyncio.sleep(seconds)

    asyncio.run(_run())


# ── 1. TUI 流: 零写屏 ──────────────────────────────────────────────────────

def test_spinner_writes_nothing_to_tui_stream(monkeypatch):
    from core.ui.spinner import active_count

    qs = _QuietStream()
    monkeypatch.setattr(sys, "stdout", qs)
    _spin_for()
    assert qs.text == "", f"TUI 下 spinner 不许写屏, 实际写了: {qs.text!r}"
    assert active_count() == 0, "退出时必须把计数还回去 (StreamView 靠它判断)"


def test_active_count_and_activity_alive_while_spinning(monkeypatch):
    from core.ui.spinner import activity, active_count, shimmer_spinner

    qs = _QuietStream()
    monkeypatch.setattr(sys, "stdout", qs)
    seen = {}

    async def _run():
        async with shimmer_spinner("Thinking…") as sp:
            seen["count"] = active_count()
            seen["activity"] = activity()
            await sp.update("Generating report…")
            seen["after_update"] = activity()
            await asyncio.sleep(0.05)
        seen["count_after"] = active_count()
        seen["activity_after"] = activity()

    asyncio.run(_run())
    assert seen["count"] == 1, "计数必须保留 (StreamView 防撕裂依赖它)"
    assert seen["count_after"] == 0
    assert seen["activity"] is not None, "底栏要能读到活动"
    msg, secs = seen["activity"]
    assert msg == "Thinking…" and secs >= 0
    assert seen["after_update"][0] == "Generating report…", "update() 要同步活动文案"
    assert seen["activity_after"] is None, "退出后活动快照必须清空"


# ── 2. 普通流: 老行为不变 ──────────────────────────────────────────────────

def test_spinner_still_animates_on_plain_stream(monkeypatch):
    ps = _PlainStream()
    monkeypatch.setattr(sys, "stdout", ps)
    _spin_for()
    assert "\r" in ps.text, "普通终端仍要原地重画 (`\\r` 帧)"
    assert "Thinking…" in ps.text and "esc to interrupt" in ps.text, (
        f"非 TUI 路径不许改行为, 实际: {ps.text!r}")


def test_quiet_flag_defaults_to_false_for_unknown_streams():
    from core.ui.spinner import _quiet_stream

    assert _quiet_stream(_PlainStream()) is False
    assert _quiet_stream(_QuietStream()) is True
    assert _quiet_stream(None) is False, "没有标记的对象一律当普通流"


def test_env_switch_quiets_even_a_plain_terminal(monkeypatch):
    """`XIAOLEI_SPINNER=0`: 任何终端都不画帧 (用户不想看动画时的开关)。"""
    from core.ui.spinner import _quiet_stream

    ps = _PlainStream()
    monkeypatch.setenv("XIAOLEI_SPINNER", "0")
    assert _quiet_stream(ps) is True
    monkeypatch.setattr(sys, "stdout", ps)
    _spin_for()
    assert ps.text == "", f"开关关掉后不许再写屏: {ps.text!r}"


# ── 3. 端到端: 桥接缓冲里永不出现 spinner 文案 ────────────────────────────

def test_bridge_buffer_never_receives_spinner_text(monkeypatch):
    """真 TuiStream → LogBuffer: 用户在日志区/输入行都看不到那行。"""
    from cli.tui_bridge import LogBuffer, TuiStream

    buf = LogBuffer()
    assert TuiStream(buf, None).tui_bridge is True, "桥必须带 tui_bridge 标记"
    monkeypatch.setattr(sys, "stdout", TuiStream(buf, None))
    buf.feed("2026-10-30 WARNING Agnes 429 退避结束\n")
    _spin_for()
    text = buf.text()
    assert "Thinking" not in text, f"spinner 文案漏进日志: {text!r}"
    assert "esc to interrupt" not in text
    assert "Agnes 429" in text, "正常日志照旧"


# ── 4. 状态行: 思考中在底栏 ────────────────────────────────────────────────

def _line_text(segs):
    return "".join(t for _, t in segs)


def test_status_line_shows_thinking_activity():
    from cli.tui_chrome import ChromeInfo, status_lines

    lines = status_lines(120, ChromeInfo(mode="think", activity="⏳ Thinking 4.2s"))
    line2 = _line_text(lines[1])
    assert "⏳ Thinking 4.2s" in line2, f"思考状态必须在状态行, 实际 {line2!r}"
    assert "就绪" not in line2, "思考中不许再写'就绪' (自相矛盾)"
    assert line2.startswith("▶▶ think"), "模式段仍在最前"


def test_status_line_idle_still_shows_ready():
    from cli.tui_chrome import ChromeInfo, status_lines

    lines = status_lines(120, ChromeInfo())
    assert "就绪" in _line_text(lines[1])
    assert "⏳" not in _line_text(lines[1])


def test_status_line_keeps_runtime_counters_next_to_activity():
    from cli.tui_chrome import ChromeInfo, status_lines

    lines = status_lines(160, ChromeInfo(
        mode="think", activity="⏳ Thinking 4.2s",
        runtime="工具5次 · 成功4/失败1"))
    line2 = _line_text(lines[1])
    assert "⏳ Thinking 4.2s" in line2 and "工具5次" in line2
    assert line2.index("⏳") < line2.index("工具5次"), "活动在最前 (先看'在等什么')"


def test_collector_reads_spinner_activity(monkeypatch):
    """采集线程每 tick 读 spinner.activity() —— 纯内存, 不读盘。"""
    import core.ui.spinner as sp
    from cli.tui_chrome import ChromeCollector

    monkeypatch.setattr(sp, "activity", lambda: ("Summarizing…", 7.5))
    c = ChromeCollector(_FakeCli())
    # 慢数据源 (git 子进程 / 读标题文件) 全打桩 —— 只验"活动段进快照"
    monkeypatch.setattr(c, "_git", lambda: ("main", ""))
    monkeypatch.setattr(c, "_title_file", lambda: "")
    monkeypatch.setattr(c, "_model", lambda: "agnes-2.5-flash")
    monkeypatch.setattr(c, "_ctx", lambda: "0")
    c.refresh(slow=True)
    assert c.snapshot().activity == "⏳ Summarizing 7.5s", c.snapshot().activity

    monkeypatch.setattr(sp, "activity", lambda: None)
    c.refresh(slow=True)
    assert c.snapshot().activity == "", "空闲必须空串 (不会显示 0.0s)"


def test_collector_activity_survives_broken_spinner(monkeypatch):
    import core.ui.spinner as sp
    from cli.tui_chrome import ChromeCollector

    def _boom():
        raise RuntimeError("spinner module exploded")

    monkeypatch.setattr(sp, "activity", _boom)
    assert ChromeCollector(_FakeCli())._activity() == "", "旁路数据源炸了不许影响底栏"


# ── 5. 执行中底栏提示真键位 ────────────────────────────────────────────────

def test_status_bar_hint_says_ctrl_c_while_dispatching():
    from cli.pt_app import PTInputSession

    s = PTInputSession(_FakeCli(), persistent=True)
    s._dispatch_task = object()          # 模拟"有命令正在跑"
    text = "\n".join(_line_text(ln) for ln in s._status_lines(140))
    assert "ctrl+c" in text, f"执行中要教用户按 ctrl+c, 实际 {text!r}"
    assert "esc to interrupt" not in text


def test_status_bar_hint_idle_has_no_interrupt_note():
    from cli.pt_app import PTInputSession

    s = PTInputSession(_FakeCli(), persistent=True)
    text = "\n".join(_line_text(ln) for ln in s._status_lines(140))
    assert "ctrl+c 中断" not in text, "空闲时别喊着怎么中断"
