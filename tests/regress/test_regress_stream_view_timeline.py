"""StreamView 方案 A 单流时间线 — 渲染行为与接线回归守卫 (2026-10-28)。

根因: 全屏覆盖层 (cli/fleet_live.py, alt-screen + fd 静音 dup2 + 键读线程) 叠了
四层补丁, 信息架构从未设计 — 日志抢屏 / 双栏挤压截断 / 无时间锚 / 双状态行口径
不一致 / 键位过载。用户拍板方案 A (演示页已验收): 不打断主打印流, 子代理 = 流内
的一行活动线, 引擎基础设施 WARNING 折叠摘要, 每轮末唯一 M3 口径, 全行时间锚。

守卫目标 (最小面, 先红后绿同 commit):
  1. 门控: 非 TTY → stream_view_guard() 落 no-op (与 legacy 等价); 
     XIAOLEI_STREAM_VIEW=0 → chat_handler._fleet_live_guard() 回退 legacy guard。
  2. 时间线行为: STATE running → 标题行; 前台窗口 (main TOOL_START..END) 才有
     原地活动线 (\\r + \\x1b[K); 后台窗口子代理 TOOL_END → 落定行; RESULT →
     终态行 (交付文件/错误首行)。
  3. 顺序红线: main TOOL_END 必须先落定活动线再轮到主代理打印 (单线程 
     publish→回调→print 保序的反面就是撕行)。
  4. spinner 活跃期零写屏 (延迟队列), 下一个落定时机冲出 — 流零丢失。
  5. 基础设施事件合并: THROTTLE 事件 + note_infra (429 退避日志不在其口径,
     防 THROTTLE 双计) → main TOOL_END 时一条 `△ ×N` 摘要。
  6. _InfraNoiseFilter: 视图活跃时消息匹配 → 计数 + 终端静音 (return False);
     无活跃视图 → 放行 (REPL 空闲时红字照旧, 不改变既有习惯)。
  7. 每轮末 (main ROUND) 一条 M3 状态行 (events.status_line 单一来源)。
"""
import asyncio
import io
import time

import pytest

from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind


class FakeBus:
    """最小 bus 面 — 只供 StreamView 注入; M3/卡片用真 bus 单独测。"""

    def __init__(self):
        self.cards = []
        self.subs = []

    def subscribe(self, cb):
        self.subs.append(cb)

    def unsubscribe(self, cb):
        pass

    def agents(self, running_only=False):
        return self.cards


def mk(kind, sid, label="", task="", **data):
    return AgentEvent(kind=EventKind(kind), agent_sid=sid, agent_label=label,
                      agent_task=task, ts=time.time(), data=data)


class Clock:
    def __init__(self):
        self.t = 1700000000.0

    def __call__(self):
        self.t += 0.5
        return self.t


async def _drive(events, spinner_busy=False):
    """注入式 StreamView 喂事件序列, 返回全部输出 (soak 驱动)。"""
    from cli.stream_view import StreamView

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())
    async with view as v:
        v._spinner_busy = lambda: spinner_busy  # 测试注入: spinner 忙标志可控
        for ev in events:
            v._on_bus_event(ev)
    return buf.getvalue()


def _mk_orchestration_events():
    return [
        mk("tool_start", "main"),
        mk("state", "sid1", "analyze", "分析服务器核心链路", state="running"),
        mk("tool_start", "sid1", "analyze", "分析服务器核心链路",
           tool="read_file", intent="读 server/handlers.py", args_summary="handlers.py"),
        mk("tool_end", "main"),
        mk("tool_end", "sid1", "analyze", "分析服务器核心链路",
           ok=True, result_summary="120 行, 5 个路由"),
        mk("result", "sid1", "analyze", "分析服务器核心链路",
           success=True, state="completed", summary="server_report 已写",
           files=["artifacts/server_report.md"]),
    ]


def test_gate_non_tty_noop():
    """门控: 流水/CI (非 TTY 且零注入) → no-op 上下文, 与 legacy 语义等价。"""
    from cli.stream_view import _NoopView, stream_view_guard

    guard = stream_view_guard()
    assert isinstance(guard, _NoopView)

    async def _run():
        async with guard:
            await asyncio.sleep(0)

    asyncio.run(_run())  # 零写零订阅, 不炸即可


def test_chat_handler_env_off_falls_back_legacy(monkeypatch):
    """XIAOLEI_STREAM_VIEW=0 → chat_handler._fleet_live_guard() 回退 legacy。"""
    import cli.fleet_live as fl
    from cli.handlers.chat_handler import _fleet_live_guard

    marker = object()

    def _legacy():
        return marker

    monkeypatch.setattr(fl, "fleet_live_guard", _legacy)
    monkeypatch.setenv("XIAOLEI_STREAM_VIEW", "0")
    assert _fleet_live_guard() is marker, "开关必须回退 legacy 覆盖层"


def test_chat_handler_default_uses_stream_view(monkeypatch):
    """默认 (无开关) → stream_view_guard 路径 (非 TTY → no-op 形状)。"""
    import cli.fleet_live as fl
    from cli.handlers.chat_handler import _fleet_live_guard
    from cli.stream_view import _NoopView

    def _legacy_should_not_run():
        raise AssertionError("XIAOLEI_STREAM_VIEW 未关时不得走 legacy 路径")

    monkeypatch.setattr(fl, "fleet_live_guard", _legacy_should_not_run)
    monkeypatch.delenv("XIAOLEI_STREAM_VIEW", raising=False)
    guard = _fleet_live_guard()
    assert isinstance(guard, _NoopView), "非 TTY 测试环境默认落 stream_view no-op"


@pytest.mark.parametrize("busy", [False, True])
def test_foreground_park_and_background_settled(busy):
    """前台窗口有原地活动线; spinner 忙时活动线消失但落定行仍补出 (延迟队列)。"""
    out = asyncio.run(_drive(_mk_orchestration_events(), spinner_busy=busy))
    # 2026-10-30 迁移: 起跑不再是一行标题, 而是 3~4 行圆角块 (地标) —
    # 断言点从"整行标题"改为"块顶框 + 任务 + 起跑标记", 覆盖同一语义 (起跑要看得见)。
    assert "╭─ " in out and "分析服务器核心链路" in out, "起跑必须落块 (地标)"
    assert "已起跑" in out
    assert "交付: artifacts/server_report.md" in out, "终态行必须落"
    assert "120 行, 5 个路由" in out
    if busy:
        assert "\r" not in out, "spinner 忙 → 零写屏, 不出活动线"
    else:
        assert "\r" in out and "\x1b[K" in out, "前台窗口 → \\r 原地活动线"
    assert out.index("已起跑") < out.index("交付: artifacts/server_report.md")


def test_foreground_live_row_exists_without_spinner():
    """spinner 空闲 + 前台窗口 → 存在 \\r 活动行 (stream 内唯一非 \\n 行)。"""
    from cli.stream_view import StreamView

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())
    async def _run():
        async with view as v:
            v._on_bus_event(mk("tool_start", "main"))
            v._on_bus_event(mk("state", "sid1", "analyze", "任务A", state="running"))
            v._on_bus_event(mk("tool_start", "sid1", "analyze", "任务A",
                               tool="read_file", intent="读 a.py"))
    asyncio.run(_run())
    asyncio.run(_run())
    assert "\r" in buf.getvalue(), "前台窗口必须出现 \\r 原地活动线"
    assert "任务A" in buf.getvalue() or "analyze" in buf.getvalue()
    # park 行不自动换行 (guard exit 才落定成历史行)


def test_main_tool_end_settles_before_m1_print():
    """顺序红线: main TOOL_END → 先落定活动线(\n 结尾), 之后才轮到 M1 行。"""
    from cli.stream_view import StreamView

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())

    async def _run():
        async with view as v:
            v._on_bus_event(mk("tool_start", "main"))
            v._on_bus_event(mk("state", "sid1", "analyze", "任务A", state="running"))
            v._on_bus_event(mk("tool_start", "sid1", "analyze", "任务A",
                               tool="grep", intent="找路由"))
            # 模拟单线程保序: main TOOL_END 回调先到, 然后主代理 print M1 行
            v._on_bus_event(mk("tool_end", "main"))
            buf.write("◆ orchestrate · 编排 4 任务\n")   # 主代理 M1 行 (模拟)
            assert not v._parked, "main TOOL_END 后活动线必须已落定"

    asyncio.run(_run())
    out = buf.getvalue()
    # M1 行不得拼接在活动线后面 — 它必须出现在 \n 之后
    m1_at = out.index("◆ orchestrate")
    assert out[m1_at - 1] == "\n", "M1 行必须从行头开始 (活动线已落定)"


def test_spinner_busy_defers_and_flushes_on_next_settle():
    """spinner 活跃期: 只更新状态不写屏; 下一个落定时机冲延迟队列 — 零丢失。"""
    from cli.stream_view import StreamView

    busy = [True]
    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())

    async def _run():
        async with view as v:
            v._spinner_busy = lambda: busy[0]
            # 前台窗口在开, 但 spinner 忙 → 不写屏
            v._on_bus_event(mk("tool_start", "main"))
            v._on_bus_event(mk("state", "sid1", "analyze", "任务A", state="running"))
            v._on_bus_event(mk("result", "sid1", "analyze", "任务A",
                               success=False, state="error", error="timeout"))
            assert buf.getvalue() == "", "spinner 忙时零写屏"
            assert view._deferred, "延迟队列必须积住终态行"
            # spinner 退出 → 下一个 main 事件冲出
            busy[0] = False
            v._on_bus_event(mk("tool_end", "main"))

    asyncio.run(_run())
    out = buf.getvalue()
    assert "timeout" in out, "延迟终态行必须在下一个落定时机冲出 (流零丢失)"


def test_infra_merge_throttle_and_note_infra():
    """THROTTLE 事件 + note_infra 合并进一条 △ 摘要, main TOOL_END 时冲出。"""
    from cli.stream_view import StreamView

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())

    async def _run():
        async with view as v:
            v._on_bus_event(mk("tool_start", "main"))
            v._on_bus_event(mk("throttle", "main", provider="Agnes", backoff_s="3.2"))
            v.note_infra("Agnes 限速排队超时 → fail-open 放行")   # logging 通道
            assert buf.getvalue() == "", "合并期内不逐条滚屏"
            v._on_bus_event(mk("tool_end", "main"))

    asyncio.run(_run())
    out = buf.getvalue()
    assert "基础设施事件 ×2" in out, "THROTTLE + 日志通道合并计数"
    assert "Agnes" in out and "fail-open" in out
    assert out.count("△") == 1, "一条 △ 摘要, 不抢屏"


def test_result_error_line_contains_error_headline():
    out = asyncio.run(_drive([
        mk("state", "sid9", "writer", "写报告", state="running"),
        mk("result", "sid9", "writer", "写报告",
           success=False, state="error", error="LLM 429 熔断: 全后端不可用"),
    ]))
    assert "✗" in out and "writer" in out
    assert "LLM 429 熔断" in out, "失败终态必须带错误首行"


def test_infra_noise_filter_routes_only_when_view_active(monkeypatch):
    """_InfraNoiseFilter: 活跃视图 → 静音 + 汇入; 无活跃视图 → 放行照旧。"""
    import logging

    import cli.logging_system as ls
    from cli import stream_view as sv

    def _rec(msg):
        return logging.LogRecord("x", logging.WARNING, "p", 1, msg, None, None)

    f = ls._InfraNoiseFilter()
    # 无活跃视图 → 放行 (REPL 空闲时红字照旧)
    monkeypatch.setattr(sv, "active_stream_view", lambda: None)
    assert f.filter(_rec("Agnes 限速排队超时 → fail-open 放行")) is True
    # 活跃视图 → 静音 + 汇入
    class _View:
        def __init__(self): self.n = 0; self.last = ""
        def note_infra(self, msg): self.n += 1; self.last = msg
    v = _View()
    monkeypatch.setattr(sv, "active_stream_view", lambda: v)
    assert f.filter(_rec("Agnes 限速排队超时 → fail-open 放行")) is False
    assert v.n == 1 and "fail-open" in v.last
    # 非 infra 消息 → 永远放行
    assert f.filter(_rec("MCP 工具 read_file 丢弃")) is True
    # 429 退避日志不在该口径 (THROTTLE 已计, 防双计)
    assert f.filter(_rec("Agnes 429 退避 3.2s 后重试 (1/2)")) is True and v.n == 1


def test_round_status_line_uses_real_bus_m3():
    """main ROUND → 一条 M3 状态行 (口径 = events.status_line 单一来源)。"""
    from core.multi_agent_v2.agents.subagent.events import (
        MAIN_AGENT_SID, get_event_bus)
    from cli.stream_view import StreamView

    bus = get_event_bus()
    bus.reset()
    try:
        buf = io.StringIO()
        view = StreamView(out=buf, bus=bus, now=Clock())

        async def _run():
            async with view as v:
                # 视图已在 __aenter__ 订阅真 bus; publish 同时更新 M3 快照 + 推视图
                bus.publish(mk("tool_start", MAIN_AGENT_SID, tool="grep",
                               intent="找路由"))
                bus.publish(mk("tool_end", MAIN_AGENT_SID, tool="grep",
                               ok=True, result_summary="3 命中"))
                bus.publish(mk("round", MAIN_AGENT_SID, rounds_done=1))

        asyncio.run(_run())
        out = buf.getvalue()
        assert "工具1次" in out, "M3 行 (状态口径) 随轮末落一条"
    finally:
        bus.reset()


def test_simplelogger_infra_routes_to_active_view(monkeypatch, capsys):
    """SimpleLogger 通道补口: cli 侧 log_warning 也不许打穿活动线。

    根因: SimpleLogger._write 直接 print, 不经过 logging.root —— `_InfraNoiseFilter`
    只覆盖引擎侧 logger.warning。执行期视图活跃时, cli 侧一条基建 WARNING
    (如 "子代理执行失败，降级…" 同级的限流消息) 会原样滚屏。
    """
    import cli.logging_system as ls
    from cli import stream_view as sv

    class _View:
        def __init__(self):
            self.n = 0
            self.last = ""

        def note_infra(self, msg):
            self.n += 1
            self.last = msg

    v = _View()
    logger = ls.get_logger()
    logger.set_log_to_console(True)

    # 活跃视图 + 基建 WARNING → 汇入计数, 终端静音
    monkeypatch.setattr(sv, "active_stream_view", lambda: v)
    ls.log_warning("Agnes 限速排队超时 → fail-open 放行")
    assert v.n == 1 and "fail-open" in v.last
    assert "fail-open" not in capsys.readouterr().out, "汇入后不得再打屏"

    # 非基建 WARNING → 照旧上屏 (用户可见的失败提示不能被吞)
    ls.log_warning("子代理执行失败，降级到 WorkAgent")
    assert "WorkAgent" in capsys.readouterr().out

    # 429 退避日志不在该口径 (THROTTLE 事件已计, 防双计)
    ls.log_warning("Agnes 429 退避 3.2s 后重试 (1/2)")
    assert "429" in capsys.readouterr().out and v.n == 1

    # 视图未激活 → 放行 (REPL 空闲时红字照旧)
    monkeypatch.setattr(sv, "active_stream_view", lambda: None)
    ls.log_warning("LLM 全后端不可用")
    assert "全后端不可用" in capsys.readouterr().out

    # INFO 级不参与折叠 (只是普通提示)
    monkeypatch.setattr(sv, "active_stream_view", lambda: v)
    ls.log_info("限速排队计数 3")
    assert "限速排队计数 3" in capsys.readouterr().out and v.n == 1


def test_sub_round_comes_from_round_event_not_card():
    """活动线轮次: ROUND 事件为主源 — bus 卡为空 (无快照) 也能显示 r/max。"""
    from cli.stream_view import StreamView

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())

    async def _run():
        async with view as v:
            v._on_bus_event(mk("tool_start", "main"))
            v._on_bus_event(mk("state", "sid1", "analyze", "任务A", state="running"))
            v._on_bus_event(mk("tool_start", "sid1", "analyze", "任务A",
                               tool="grep", intent="找路由"))
            v._on_bus_event(mk("round", "sid1", "analyze", "任务A",
                               rounds_done=2, max=10))
            assert v._flow["sid1"]["rounds"] == 2
            assert v._flow["sid1"]["max_rounds"] == 10
            v._render_park()
            assert "2/10" in buf.getvalue(), "卡快照缺失时轮次仍须来自 ROUND 事件"

    asyncio.run(_run())


def test_settled_line_never_tears_live_row():
    """落定行红线: 活动线 park 期间来一条 `△` 摘要, 必须从行头开始。"""
    from cli.stream_view import StreamView

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())

    async def _run():
        async with view as v:
            v._on_bus_event(mk("tool_start", "main"))
            v._on_bus_event(mk("state", "sid1", "analyze", "任务A", state="running"))
            v._on_bus_event(mk("tool_start", "sid1", "analyze", "任务A",
                               tool="grep", intent="找路由"))
            assert v._parked, "前提: 前台窗口活动线已 park"
            v.note_infra("Agnes 限速排队超时 → fail-open 放行")
            v._on_bus_event(mk("tool_end", "main"))

    asyncio.run(_run())
    out = buf.getvalue()
    assert "\x1b[K[" not in out, "落定行不得紧贴活动线的清尾序列 (会拼成一行)"
    summ = [ln for ln in out.split("\n") if "△" in ln]
    assert len(summ) == 1 and summ[0].startswith("["), "`△` 摘要必须从行头开始"
    assert "基础设施事件 ×1" in out


def test_infra_summary_flushes_at_view_exit():
    """收尾 LLM 期间的 429 落在最后一个 main TOOL_END 之后 — guard 退出必须补冲。"""
    from cli.stream_view import StreamView

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())

    async def _run():
        async with view as v:
            v._on_bus_event(mk("tool_start", "main"))
            v._on_bus_event(mk("tool_end", "main"))
            v._on_bus_event(mk("throttle", "main", provider="Agnes", backoff_s="3.2"))

    asyncio.run(_run())
    assert "基础设施事件 ×1" in buf.getvalue(), "退出时不得丢掉未冲的基建摘要"


def test_view_bypass_never_raises():
    """旁路红线: 事件回调炸不出去 (渲染层任何内部异常都被吞, 不打断主流程)。"""

    class BoomData:
        def __getitem__(self, k):
            raise RuntimeError("boom")

        def get(self, *a, **kw):
            raise RuntimeError("boom")

        def keys(self):
            raise RuntimeError("boom")

    from cli.stream_view import StreamView
    import dataclasses

    buf = io.StringIO()
    view = StreamView(out=buf, bus=FakeBus(), now=Clock())

    async def _run():
        async with view as v:
            ev = dataclasses.replace(
                mk("state", "sidX", "lbl", "task", state="running"),
                data=BoomData())
            v._on_bus_event(ev)  # 必须吞掉异常
            v._on_bus_event(mk("tool_end", "main"))

    asyncio.run(_run())  # 能照常走完即守卫成立
