"""回归守卫: C4 status_line 未派子代理文案

根因: events.py status_line 未派过子代理时显示 "子代理0/0", 像统计坏了,
实际语义是"无子代理"。修法: 主段 main_spawn==0 且 total==0 → "子代理无";
子段 total==0 → "子代理无"。
"""

from core.multi_agent_v2.agents.subagent.events import (
    AgentEventBus, status_line, MAIN_AGENT_SID,
)


def _bus_with_main_tool_end(tool_name: str) -> AgentEventBus:
    """构造含一条 main TOOL_END 事件的 bus (直接 publish, 不走全局单例)"""
    import time
    from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind
    bus = AgentEventBus()
    ts = time.time()
    bus.publish(AgentEvent(ts, "main", "main", "", EventKind.TOOL_START, {"tool": tool_name}))
    bus.publish(AgentEvent(ts, "main", "main", "", EventKind.TOOL_END,
                           {"tool": tool_name, "ok": True, "result_summary": "done", "raw_output": ""}))
    return bus


def test_no_subs_shows_wu():
    """未派子代理 (无 task/orchestrate TOOL_END) → 主段显示 '子代理无'"""
    bus = _bus_with_main_tool_end("read_file")
    line = status_line(bus, MAIN_AGENT_SID)
    assert "子代理无" in line, f"未派子代理应显示'子代理无': {line!r}"
    assert "子代理0/0" not in line, f"不应再出现'子代理0/0': {line!r}"


def test_with_subs_shows_count():
    """派过 task → 主段显示 '子代理1/1' (有子代理则正常计数)"""
    bus = _bus_with_main_tool_end("task")
    line = status_line(bus, MAIN_AGENT_SID)
    assert "子代理" in line
    assert "子代理无" not in line, f"有 task 派子代理应显示计数而非'无': {line!r}"
    assert "1/" in line, f"应有 1/ 计数: {line!r}"


def test_sub_agent_section_no_subs():
    """子代理区 (sid != main, 无子代理快照) → '子代理无'"""
    bus = AgentEventBus()
    line = status_line(bus, "sub_x")
    assert "子代理无" in line, f"子代理区无子代理应显示'子代理无': {line!r}"
    assert "子代理0/0" not in line, f"不应再出现'子代理0/0': {line!r}"
