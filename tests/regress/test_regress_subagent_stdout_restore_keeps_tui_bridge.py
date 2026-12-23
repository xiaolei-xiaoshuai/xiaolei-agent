"""回归守卫 — 派完子代理不许把 TUI 输出桥卸掉 (2026-10-30)。

用户现场 (原话): 「怎么还有这个问题？就是如果他派子代理的时候还是会跑到这里来」
截图: 子代理块 + `[22:23:12] ✗ [general ✗终态] … LLM 调用超时` 都在, 但
**输入行位置**又出现 `⠿ Thinking… 6.8s · esc to interrupt`, `> ` 被顶掉。

根因 (真机复现, 见下方 `test_` 第一条):
    `core/multi_agent_v2/agents/subagent/spawn.py` 为了给子代理攒输出, 会临时
    `sys.stdout = io.StringIO()` (`_push_stdout`), 跑完再恢复 (`_pop_stdout`)。
    旧实现的"栈空恢复"用的是 **import 期快照** `_orig_stdout` —— 那是全屏 TUI
    **接管之前**的裸终端。于是第一次 `task` 结束的一刻:
        sys.stdout 从 TuiStream → 裸终端 (桥被永久卸掉)
    之后主代理的 `shimmer_spinner` 每帧重取 `sys.stdout`(上轮为修复"抓到旧流"
    特意改的), 拿到裸终端就照画 `\\r` 帧 —— 帧写在终端"当前光标行", 而全屏 app
    渲染完光标正停在输入行 → `> ` 被顶掉。所以**只有派过子代理之后**才复发,
    上一轮的离屏探针 (不派子代理) 因此复现不到。

修法 (两道, 缺一不可):
  A. `spawn._push_stdout` 首次压栈时记住**那一刻**的流 (`_stdout_base`),
     栈回空时恢复到它 (正常就是 TuiStream), 不再用 import 期快照;
     栈空恢复时若发现 TUI 会话仍在跑而基流是裸终端, 取桥 (壳层中途 activate 的情形)。
  B. `core.ui.spinner._quiet_stream` 增加"TUI 会话在跑"判据: 不管哪个组件把
     stdout 换成了什么, TUI 期间一律不画 `\\r` 帧 (状态交底栏)。
"""
import asyncio
import io
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class _Bridge:
    """TUI 输出桥等价物 (只需要 `tui_bridge = True` 这个标记 + write)。"""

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


class _Plain:
    """裸终端 (非 TUI) —— 没有标记。"""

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


@pytest.fixture
def spawn():
    from core.multi_agent_v2.agents.subagent import spawn as sp

    # 每个用例从"干净栈"起步 (模块级状态, 前一个用例异常退出会留垃圾)
    saved_stack = list(sp._stdout_stack)
    saved_buffers = dict(sp._stdout_buffers)
    saved_base = sp._stdout_base
    sp._stdout_stack.clear()
    sp._stdout_buffers.clear()
    sp._stdout_base = None
    yield sp
    sp._stdout_stack[:] = saved_stack
    sp._stdout_buffers.clear()
    sp._stdout_buffers.update(saved_buffers)
    sp._stdout_base = saved_base


@pytest.fixture
def tui_off(monkeypatch):
    """默认把"TUI 会话在跑"这个兜底判据关掉, 只测 spawn 的恢复逻辑。"""
    import cli.tui_bridge as tb

    monkeypatch.setattr(tb, "_session", None, raising=False)


# ── 1. 根因复现: 栈空必须恢复到"那一刻"的桥, 不是 import 期快照 ─────────────

def test_pop_restores_bridge_not_import_time_snapshot(spawn, monkeypatch, tui_off):
    bridge = _Bridge()
    monkeypatch.setattr(sys, "stdout", bridge)
    monkeypatch.setattr(spawn, "_orig_stdout", _Plain(), raising=False)

    tok = spawn._push_stdout()
    assert isinstance(sys.stdout, io.StringIO), "push 期间是子代理专属缓冲"

    spawn._pop_stdout(tok)
    assert sys.stdout is bridge, (
        "栈空必须回到压栈那一刻的流 (TUI 桥); 回到 import 期裸终端 = 桥被卸掉")


def test_captured_text_still_round_trips(spawn, monkeypatch, tui_off):
    monkeypatch.setattr(sys, "stdout", _Bridge())
    tok = spawn._push_stdout()
    print("子代理输出一行")
    captured = spawn._pop_stdout(tok)
    assert "子代理输出一行" in captured, "原有攒输出语义不能破"


# ── 2. 并发 / 嵌套: 精确配对, 最终仍回到桥 ────────────────────────────────

def test_nested_pops_go_inner_buffer_then_bridge(spawn, monkeypatch, tui_off):
    bridge = _Bridge()
    monkeypatch.setattr(sys, "stdout", bridge)

    outer = spawn._push_stdout()
    inner = spawn._push_stdout()
    assert sys.stdout is not bridge

    spawn._pop_stdout(inner)
    assert isinstance(sys.stdout, io.StringIO), "还有外层子代理在跑 → 回到它的缓冲"
    spawn._pop_stdout(outer)
    assert sys.stdout is bridge


def test_out_of_order_pops_still_end_at_bridge(spawn, monkeypatch, tui_off):
    """并发子代理里先起的先结束 (非 LIFO) 也不能把基流弄丢。"""
    bridge = _Bridge()
    monkeypatch.setattr(sys, "stdout", bridge)

    a = spawn._push_stdout()
    b = spawn._push_stdout()

    spawn._pop_stdout(a)                      # A 先结束
    assert isinstance(sys.stdout, io.StringIO), "B 还在跑 → 必须停在 B 的缓冲"
    spawn._pop_stdout(b)
    assert sys.stdout is bridge, "全部结束后必须回到桥"


def test_base_is_refreshed_on_next_round(spawn, monkeypatch, tui_off):
    """第二轮任务要以"新一轮的当前流"为基流, 不能吃上一轮残留。"""
    first = _Bridge()
    monkeypatch.setattr(sys, "stdout", first)
    spawn._pop_stdout(spawn._push_stdout())
    assert sys.stdout is first

    second = _Bridge()
    monkeypatch.setattr(sys, "stdout", second)   # 壳层又装了一次桥
    spawn._pop_stdout(spawn._push_stdout())
    assert sys.stdout is second


# ── 3. 兜底: TUI 会话在跑时, 任何流都不许画 `\r` 帧 ────────────────────────

def _spin_for(seconds: float = 0.2):
    from core.ui.spinner import shimmer_spinner

    async def _run():
        async with shimmer_spinner("Thinking…"):
            await asyncio.sleep(seconds)

    asyncio.run(_run())


def test_spinner_silent_when_tui_session_active_but_stdout_is_plain(monkeypatch):
    """即使某个组件把 stdout 换成裸终端 (本 bug 的形态), TUI 期间也不许写帧。"""
    import cli.tui_bridge as tb
    from core.ui.spinner import _quiet_stream

    plain = _Plain()
    monkeypatch.setattr(sys, "stdout", plain)
    monkeypatch.setattr(tb, "_session", object(), raising=False)   # 会话在跑
    assert _quiet_stream(plain) is True, "TUI 会话在跑 → 一律不画帧"
    _spin_for()
    assert plain.text == "", f"帧漏到裸终端 → 会糊在输入行: {plain.text!r}"


def test_plain_terminal_still_animates_when_no_tui_session(monkeypatch):
    """反面对照: 非 TUI 的 `python cli.py 任务` 路径不许被误封口。"""
    import cli.tui_bridge as tb
    from core.ui.spinner import _quiet_stream

    plain = _Plain()
    monkeypatch.setattr(sys, "stdout", plain)
    monkeypatch.setattr(tb, "_session", None, raising=False)
    assert _quiet_stream(plain) is False
    _spin_for()
    assert "esc to interrupt" in plain.text


def test_subagent_capture_does_not_collect_spinner_frames(spawn, monkeypatch):
    """子代理跑动期间 spinner 帧不许被攒进它的输出缓冲 (否则回放成 `[子代理] ⠙ Thinking…`)。"""
    import cli.tui_bridge as tb
    from core.ui.spinner import shimmer_spinner

    monkeypatch.setattr(sys, "stdout", _Bridge())
    monkeypatch.setattr(tb, "_session", object(), raising=False)   # TUI 会话在跑

    tok = spawn._push_stdout()

    async def _run():
        async with shimmer_spinner("Thinking…"):
            await asyncio.sleep(0.15)

    asyncio.run(_run())
    captured = spawn._pop_stdout(tok)
    assert "esc to interrupt" not in captured and "Thinking" not in captured, (
        f"spinner 帧混进子代理输出, 会被当正文回放: {captured!r}")


# ── 4. 端到端: 真 TuiStream + LogBuffer, 派完子代理后缓冲仍收得到日志 ────

def test_real_bridge_survives_subagent_round(monkeypatch, tui_off):
    from cli.tui_bridge import LogBuffer, TuiStream

    buf = LogBuffer()
    bridge = TuiStream(buf, None)
    monkeypatch.setattr(sys, "stdout", bridge)
    monkeypatch.setattr(sys, "stderr", bridge, raising=False)

    from core.multi_agent_v2.agents.subagent import spawn as sp

    saved_stack = list(sp._stdout_stack)
    saved_buffers = dict(sp._stdout_buffers)
    saved_base = sp._stdout_base
    sp._stdout_stack.clear()
    sp._stdout_buffers.clear()
    sp._stdout_base = None
    try:
        sp._pop_stdout(sp._push_stdout())
        assert sys.stdout is bridge, "真桥必须还装着"

        _spin_for(0.15)
        print("[主代理] 子代理跑完之后的正常输出")

        text = buf.text()
        assert "Thinking" not in text and "esc to interrupt" not in text, (
            f"spinner 文案漏进日志区: {text!r}")
        assert "子代理跑完之后的正常输出" in text, (
            "桥被卸掉后主代理输出会直写终端 (日志区收不到), 这是同一根因的另一症状")
    finally:
        sp._stdout_stack[:] = saved_stack
        sp._stdout_buffers.clear()
        sp._stdout_buffers.update(saved_buffers)
        sp._stdout_base = saved_base
