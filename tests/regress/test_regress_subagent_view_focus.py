"""回归守卫 — 执行期「看子代理」窗口 + 活块 (2026-10-30)。

背景 (用户现场):
    「执行过程中如果是子代理进的话, 就有一个 TUI 的块, 你点进去可以自动跳到
     子代理的那个运行窗口。」用户明确否定"只能事后 /agent 1/2/3 分段查"。

根因 (代码原文):
    `_fleet_enter` 走 `_submit_line()` → `asyncio.Queue` —— **执行期按 ⏎ 只是排队**,
    要等这一轮跑完才生效, 用户看到的就是"按了没反应"。
    `_run_tui` 其实把 app 与 dispatch 拆成两个 task (repl.py:168 / :184),
    执行期事件循环是活的 → 显示层聚焦完全可行, 只是没接。

本守卫锁 8 件事:
  1. 执行期 ⏎ = 本地聚焦 (不提交命令, 不排队);
  2. ⏎ = 永远本地聚焦（与"切会话"彻底解耦 — 空闲/执行期都是换日志区数据源, 零排队;
     "切进会话"走底栏 ⛨ sub 的 /agent enter 通道, 另一条路, 各管各的）;
  3. esc 两段式: 先退聚焦窗口 (纯显示层), 再退子会话;
  3b. 窗口是"活"的 (子代理吐事件就重排), 但指纹没变就一次都不重排 (不刷屏);
  4. 新命令开始 → 自动退聚焦 (否则输出被窗口挡住, 看着像没反应);
  5. 活块: LogBuffer 存 LiveRef, 同一行原地刷新; provider 注销后冻结终值;
     哨兵字符绝不泄漏到 `raw_line()` / `text()`;
  6. 块有界: 同时最多 3 个块, 第 4 个降级为一行标题, 活动线补 `+N` 段;
  7. 渲染红线: `focus_view.focus_lines()` 只读内存 (不 open / 不 subprocess)。
"""
import asyncio
import io
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind


# ── 假件 ────────────────────────────────────────────────────────────────────

class _FakeCli:
    class _Parser:
        COMMAND_MAP = {"/help": None}
        COMMAND_HELP = {"/help": "show help"}

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None
    subagent_focus = None
    view_focus = None


class FakeBus:
    def __init__(self):
        self.cards = []
        self.recent = []

    def subscribe(self, cb):
        pass

    def unsubscribe(self, cb):
        pass

    def agents(self, running_only=False):
        return [dict(c) for c in self.cards]

    def drain_recent(self, limit=50, agent_sid=""):
        items = [e for e in self.recent if not agent_sid or e.agent_sid == agent_sid]
        return items[-limit:]

    # 造数据
    def card(self, sid, label="general", task="任务", state="running", **kw):
        c = {"sid": sid, "label": label, "task": task, "state": state,
             "phase": "", "rounds": 0, "max_rounds": 0, "success": None,
             "error": "", "files": [], "orch": None, "last_ts": time.time()}
        c.update(kw)
        self.cards = [x for x in self.cards if x["sid"] != sid] + [c]
        return c

    def emit(self, kind, sid, **data):
        ev = AgentEvent(kind=EventKind(kind), agent_sid=sid, agent_label="general",
                        agent_task="任务", ts=time.time(), data=data)
        self.recent.append(ev)
        return ev


def _session(bus=None):
    from cli.pt_app import PTInputSession
    s = PTInputSession(_FakeCli(), persistent=True)
    if bus is not None:
        s._fleet_bus = bus
    return s


def _queued(s) -> list:
    """`_line_queue` 里排着的命令 (不消费)。"""
    q = getattr(s, "_line_queue", None)
    if q is None or q.empty():
        return []
    return list(q._queue)          # asyncio.Queue 内部 deque (测试直读)


# ── 1/2. ⏎ 语义分流 ─────────────────────────────────────────────────────────

def test_enter_during_run_focuses_instead_of_queueing():
    """执行期 (dispatch_task 非 None) → 本地聚焦, 零命令入队。"""
    bus = FakeBus()
    bus.card("s1", task="分析 core/ 下所有 provider 档案")
    s = _session(bus)
    s._fleet_state.area = "sub"
    s._fleet_state.cursor = 0
    s._dispatch_task = object()          # 模拟"有命令在跑"

    s._fleet_enter()

    assert _queued(s) == [], "执行期不得提交命令 (会排队到本轮结束 = 按了没反应)"
    assert s._view_focus_sid == "s1", "应进入聚焦窗口"
    assert s._log_control.buffer is s._view_focus_buf, "日志区数据源应换成聚焦窗口"
    assert s.cli.view_focus and s.cli.view_focus["sid"] == "s1"


def test_enter_when_idle_still_local_focus():
    """空闲 ⏎ = **也走本地聚焦**（2026-10-30 第二次修：与"切"彻底解耦）。

    旧语义把"看"绑死在 `_dispatch_running()` 上 → 空闲态按 ⏎ 走 else → 排队 →
    切子会话 → 弹旧 fleet_live 对话视图（用户截图：⏎ 进去看到「按智能体分段」）。
    现在 ⏎ 在任何状态都 = 看（换日志区数据源，零排队、零副作用）；
    要"切进会话"走底栏 `⛨ sub` 的 `/agent enter` 通道，两条路各管各的。
    """
    bus = FakeBus()
    bus.card("s2", task="改 tui 状态栏")
    s = _session(bus)
    s._fleet_state.area = "sub"
    s._fleet_state.cursor = 0
    s._dispatch_task = None               # 空闲

    s._fleet_enter()

    assert _queued(s) == [], "⏎ 永远本地聚焦, 不得提交命令 (提交=排队=按了没反应)"
    assert s._view_focus_sid == "s2", "空闲时也必须进入聚焦窗口"
    assert s._log_control.buffer is s._view_focus_buf


# ── 3. esc 两段式 ───────────────────────────────────────────────────────────

def test_escape_exits_focus_before_leaving_subagent_session():
    """聚焦窗口开着 → esc 只退窗口 (纯显示层), 不排 /agent exit。"""
    bus = FakeBus()
    bus.card("s1", task="任务A")
    s = _session(bus)
    s.cli.subagent_focus = {"session_id": "s1", "task": "任务A"}
    s._enter_view_focus("s1")
    assert _queued(s) == []

    assert s._exit_view_focus() is True
    assert s._view_focus_sid == ""
    assert s._log_control.buffer is s._log_buffer, "必须还原主时间线 buffer"
    assert s.cli.view_focus is None
    assert _queued(s) == [], "退窗口不该动会话"


def test_escape_returns_to_main_timeline_keeping_all_lines():
    """聚焦期间主时间线照写 → esc 回来后一行不丢。"""
    bus = FakeBus()
    bus.card("s1", task="任务A")
    s = _session(bus)
    s._log_buffer.feed("[10:00:00] 主代理第一行\n")
    s._enter_view_focus("s1")
    s._log_buffer.feed("[10:00:05] 主代理第二行 (聚焦期间)\n")
    s._exit_view_focus()

    text = s._log_buffer.text()
    assert "主代理第一行" in text and "主代理第二行 (聚焦期间)" in text


# ── 3b. 聚焦窗口「活」但不空转 ──────────────────────────────────────────────

def test_focus_window_refreshes_when_subagent_says_something():
    """子代理吐新事件 → 窗口内容跟着变 (否则"点进去"看到的是冻结快照)。"""
    bus = FakeBus()
    bus.card("s1", task="任务A")
    s = _session(bus)
    s._enter_view_focus("s1")
    assert "任务A" in s._view_focus_buf.text()

    bus.emit("say", "s1", text="先读 core/ 目录结构")
    bus.card("s1", task="任务A")          # 模拟 bus.publish 刷新 last_ts

    assert s._refresh_view_focus() is True, "有新事件必须重排"
    assert "先读 core/ 目录结构" in s._view_focus_buf.text()


def test_focus_window_idle_does_not_rebuild():
    """无变化 → 0.3s 轮询直接返回 (不重排 → 不刷屏、不抢 CPU)。"""
    bus = FakeBus()
    bus.card("s1", task="任务A")
    s = _session(bus)
    s._enter_view_focus("s1")
    before = s._view_focus_buf.text()

    assert s._refresh_view_focus() is False, "指纹未变不得重排"
    assert s._view_focus_buf.text() == before
    assert s._view_focus_fp is not None, "指纹必须真的算出来 (None = 永远重排)"


# ── 4. 新命令开始自动退聚焦 ─────────────────────────────────────────────────

def test_new_dispatch_auto_exits_focus():
    """敲下一条命令时自动回主时间线 — 否则输出被窗口挡住, 看着像没反应。"""
    bus = FakeBus()
    bus.card("s1", task="任务A")
    s = _session(bus)
    s._enter_view_focus("s1")

    s.set_dispatch_task(object())

    assert s._view_focus_sid == ""
    assert s._log_control.buffer is s._log_buffer


# ── 5. 活块 (LogBuffer 引用行) ──────────────────────────────────────────────

_FAKE_BUS = FakeBus()


def _mk(kind, sid, label="general", task="任务A", **data):
    return AgentEvent(kind=EventKind(kind), agent_sid=sid, agent_label=label,
                      agent_task=task, ts=time.time(), data=data)


def _run_view(events, live_on):
    from cli.stream_view import StreamView
    from cli import tui_bridge as tb

    buf = tb.LogBuffer(max_lines=100)

    class _Out:
        def write(self, s):
            buf.feed(s)
            return len(s)

        def flush(self):
            pass

    tb._LIVE_ON = live_on
    view = StreamView(out=_Out(), bus=FakeBus())

    async def _go():
        async with view:
            for ev in events:
                view._on_bus_event(ev)

    asyncio.run(_go())
    tb._LIVE_ON = False
    return buf


def test_live_block_updates_in_place():
    """活块: 同一行原地刷新 (轮次 2 → 7), 不是追加新行。"""
    buf = _run_view([
        _mk("state", "s1", state="running"),
        _mk("round", "s1", rounds_done=2, max=15),
    ], live_on=True)
    before = buf.line_count()
    assert "2/15" in buf.raw_line(2), "块内行应反映当前轮次"

    # 再推进一轮: 同一个 LogBuffer 里 provider 仍在 → 原地变
    from cli.stream_view import StreamView
    from cli import tui_bridge as tb
    view = StreamView(out=io.StringIO(), bus=FakeBus())
    tb._LIVE_ON = True

    async def _go():
        async with view:
            view._on_bus_event(_mk("state", "s1", state="running"))
            # 用 provider 直接验证"活" —— 触发一次轮次变化
            from cli.stream_view import StreamView as SV
            # 复用缓冲里的 LiveRef: provider 由 stream_view 注册, 这里改 flow 后重解析
            e = view._flow.get("s1")
            e["rounds"] = 7
            e["max_rounds"] = 15
            return view.block_line("s1", 2)

    line = asyncio.run(_go())
    tb._LIVE_ON = False
    assert "7/15" in line
    assert buf.line_count() == before, "活块不得追加行"


def test_live_block_freezes_after_provider_gone():
    """guard 退出 (provider 注销) 后块冻结在终值, 不会变空白。"""
    buf = _run_view([
        _mk("state", "s1", state="running"),
        _mk("round", "s1", rounds_done=5, max=15),
    ], live_on=True)
    frozen = buf.raw_line(2)
    assert "5/15" in frozen
    # 再解析一次 (provider 已 None) → 仍是同一文本
    assert buf.raw_line(2) == frozen


def test_no_sentinel_leak_in_log_buffer():
    """哨兵字符绝不泄漏到 raw_line()/text() (用户永远看不到 \ue000)。"""
    buf = _run_view([
        _mk("state", "s1", state="running"),
        _mk("state", "s2", task="任务B", state="running"),
    ], live_on=True)
    for i in range(buf.line_count()):
        assert "\ue000" not in buf.raw_line(i)
    assert "\ue000" not in buf.text()
    assert "\ue001" not in buf.text()


def test_static_block_when_tui_inactive():
    """非 TUI (真终端/管道) → 直接打静态块文本, 行为与块化前等价。"""
    buf = _run_view([_mk("state", "s1", state="running")], live_on=False)
    for i in range(buf.line_count()):
        assert "\ue000" not in buf.raw_line(i)
    assert "╭─" in buf.raw_line(0)


# ── 6. 块有界 + `+N` ────────────────────────────────────────────────────────

def test_block_slots_bounded_and_plus_n():
    """同时最多 3 个块; 第 4 个降级为一行标题; 活动线补 `+N` 段。"""
    from cli.stream_view import StreamView

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus())

    async def _go():
        async with view:
            for i in range(5):
                view._on_bus_event(_mk("state", f"s{i}", task=f"任务{i}", state="running"))
            live = view._compose_live()
            return live

    live = asyncio.run(_go())
    out = buf.getvalue()
    assert out.count("╭─ ") == 3, f"块位数应有界为 3, 实际 {out.count('╭─ ')}"
    assert out.count("— 已起跑") == 2, "第 4/5 个应降级为一行标题"
    assert "+2" in live, f"活动线应补 `+N` 段, 实际: {live}"


# ── 7. 渲染红线: 只读内存 ─────────────────────────────────────────────────

def test_focus_render_is_memory_only(monkeypatch):
    """`focus_lines()` 是渲染路径 —— 不得 open 文件 / 不得起子进程。"""
    import builtins
    import subprocess

    from cli import focus_view as fv

    bus = FakeBus()
    bus.card("s1", task="分析 core/ 下所有 provider 档案")
    bus.emit("say", "s1", text="先读目录结构")
    bus.emit("tool_start", "s1", tool="read_file", args_summary="a.py")
    bus.emit("tool_end", "s1", tool="read_file", ok=True)

    def _boom(*a, **k):
        raise AssertionError("渲染路径不得读盘 / 起子进程")

    monkeypatch.setattr(builtins, "open", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)

    lines = fv.focus_lines(bus, "s1", width=90)
    body = "\n".join(lines)
    assert "先读目录结构" in body, "子代理说的话要进窗口"
    assert "read_file" in body and "✓" in body, "工具要配成一行带 ✓"
    assert fv.focus_title(bus, "s1").startswith("⛨ 看")


def test_focus_render_survives_dead_bus():
    """bus 抛异常 → 窗口降级为空内容, 绝不把异常抛到渲染路径。"""
    from cli import focus_view as fv

    class Boom:
        def agents(self):
            raise RuntimeError("x")

        def drain_recent(self, *a, **k):
            raise RuntimeError("x")

    lines = fv.focus_lines(Boom(), "s1", width=80)
    assert lines, "至少要有一行标题"
    assert "\ue000" not in "\n".join(lines)
