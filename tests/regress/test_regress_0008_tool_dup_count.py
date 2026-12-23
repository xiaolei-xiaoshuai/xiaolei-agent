"""回归守卫: C8 events.py _merge TOOL_START tool_dup 计数

根因: 同一会话内模型反复调用相同工具+参数, 执行层无去重, TUI 刷屏。
UI 侧治法: _merge TOOL_START 加 per-sid LRU (32 条), 命中已见过的 key →
_stats[sid]["tool_dup"] += 1, status_line 加"重复N"段提示。

守卫策略: 直接用 AgentEventBus 单实例发 TOOL_START 事件, 断言 tool_dup 累加,
status_line 含"重复N"段 (N>0 时出现, N=0 时不出现)。
"""
import time

from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent,
    AgentEventBus,
    EventKind,
    status_line,
)


def _make_tool_start(tool: str, args_summary: str = "", ts: float = 0.0) -> AgentEvent:
    return AgentEvent(
        ts=ts or time.time(),
        agent_sid="main",
        agent_label="main",
        agent_task="test",
        kind=EventKind.TOOL_START.value,
        data={"tool": tool, "args_summary": args_summary},
    )


def test_tool_dup_increments_on_repeat():
    """同 tool+args 第二次 TOOL_START → tool_dup=1"""
    bus = AgentEventBus()
    bus.publish(_make_tool_start("web_search", "query=百度"))
    bus.publish(_make_tool_start("web_search", "query=百度"))
    stats = bus.stats().get("main", {})
    assert stats.get("tool_dup", 0) == 1, f"重复 1 次后 tool_dup 应为 1, 实际 {stats}"


def test_tool_dup_counts_multiple_repeats():
    """同 key 连续 3 次 → tool_dup=2 (第一次记账, 第2/3次命中)"""
    bus = AgentEventBus()
    for i in range(4):
        bus.publish(_make_tool_start("fetch_url", "url=https://x.com", ts=float(i)))
    stats = bus.stats().get("main", {})
    assert stats.get("tool_dup", 0) == 3, \
        f"4 次相同 TOOL_START 后 tool_dup 应为 3 (命中 3 次), 实际 {stats.get('tool_dup')}"


def test_tool_dup_different_args_not_counted():
    """不同 args_summary 不算重复"""
    bus = AgentEventBus()
    bus.publish(_make_tool_start("web_search", "query=A"))
    bus.publish(_make_tool_start("web_search", "query=B"))
    stats = bus.stats().get("main", {})
    assert stats.get("tool_dup", 0) == 0, \
        f"不同 args 不应计重复, 实际 tool_dup={stats.get('tool_dup')}"


def test_tool_dup_different_sessions_independent():
    """不同 sid 的重复互不影响"""
    bus = AgentEventBus()
    # main 重复
    bus.publish(_make_tool_start("web_search", "query=A", ts=0.1))
    bus.publish(AgentEvent(ts=0.2, agent_sid="main", agent_label="main",
                           agent_task="", kind=EventKind.TOOL_START.value,
                           data={"tool": "web_search", "args_summary": "query=A"}))
    # sub 独立
    bus.publish(AgentEvent(ts=0.3, agent_sid="sub1", agent_label="sub",
                           agent_task="", kind=EventKind.TOOL_START.value,
                           data={"tool": "web_search", "args_summary": "query=A"}))
    main_stats = bus.stats().get("main", {})
    sub_stats = bus.stats().get("sub1", {})
    assert main_stats.get("tool_dup", 0) == 1, f"main tool_dup 应为 1, 实际 {main_stats}"
    assert sub_stats.get("tool_dup", 0) == 0, f"sub1 tool_dup 应为 0, 实际 {sub_stats}"


def test_status_line_shows_dup_when_positive():
    """tool_dup>0 时 status_line 应含 '重复N' 段"""
    bus = AgentEventBus()
    bus.publish(_make_tool_start("web_search", "query=百度"))
    bus.publish(_make_tool_start("web_search", "query=百度"))
    sl = status_line(bus, "main")
    assert "重复1" in sl, f"status_line 应含 '重复1' 段, 实际: {sl!r}"


def test_status_line_no_dup_when_zero():
    """tool_dup=0 时 status_line 不应含 '重复' 段"""
    bus = AgentEventBus()
    bus.publish(_make_tool_start("web_search", "query=百度"))
    sl = status_line(bus, "main")
    assert "重复" not in sl, f"tool_dup=0 时 status_line 不应含 '重复', 实际: {sl!r}"


def test_reset_clears_tool_dup():
    """bus.reset() 应清空 tool_dup 计数"""
    bus = AgentEventBus()
    bus.publish(_make_tool_start("web_search", "query=百度"))
    bus.publish(_make_tool_start("web_search", "query=百度"))
    assert bus.stats().get("main", {}).get("tool_dup", 0) == 1
    bus.reset()
    assert "tool_dup" not in bus.stats().get("main", {}) or \
        bus.stats().get("main", {}).get("tool_dup", 0) == 0
