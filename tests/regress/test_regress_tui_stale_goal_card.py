"""守卫: TUI 旧 run 目标卡不残留到新轮 (移交卡 #2)。

现象: 上一轮任务失败后, 用户发"你好"(低意图兜底, 不进引擎),
主区仍挂"▸ 目标 · ...从上次断点继续…", 看起来像 goal 又劫持了。

根因: fleet_view.render_main 从 bus.drain_recent 取 agent_task,
但旧 run 的 PHASE/ROUND 事件仍留在 _recent 缓冲, 新 run 无对应覆盖。

修复: run_react 入口发 SESSION_START 事件; render_main 找目标
只取最近 SESSION_START 之后的 agent_task。
"""
import time
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.subagent.events import (
    AgentEventBus,
    AgentEvent,
    EventKind,
    MAIN_AGENT_SID,
    emit,
    get_event_bus,
)
from cli.fleet_view import render_main


def _make_bus() -> AgentEventBus:
    return AgentEventBus()


def _emit_phase(bus: AgentEventBus, task: str, ts: float) -> None:
    bus.publish(AgentEvent(
        ts=ts,
        agent_sid=MAIN_AGENT_SID,
        agent_label="main",
        agent_task=task,
        kind=EventKind.PHASE,
        data={"phase": "react"},
    ))


def _emit_session_start(bus: AgentEventBus, ts: float) -> None:
    bus.publish(AgentEvent(
        ts=ts,
        agent_sid=MAIN_AGENT_SID,
        agent_label="main",
        agent_task="",
        kind=EventKind.SESSION_START,
        data={},
    ))


class TestTuiNoStaleGoalCard:
    """移交卡 #2: 旧 run 目标卡不残留到新轮。"""

    def test_stale_goal_shows_without_session_start(self) -> None:
        """[RED] 无 SESSION_START 时, 旧 agent_task 仍被渲染 → 复现 bug。"""
        bus = _make_bus()
        _emit_phase(bus, "分析百度热搜数据", 1000.0)
        # 旧 run 结束后, 无新 SESSION_START
        lines = render_main(bus)
        goal_lines = [l for l in lines if "▸ 目标" in str(l)]
        assert len(goal_lines) >= 1
        assert "分析百度热搜数据" in str(goal_lines[0])

    def test_stale_goal_cleared_after_session_start(self) -> None:
        """[GREEN] 新 SESSION_START 之后, 旧 agent_task 不显示。"""
        bus = _make_bus()
        _emit_phase(bus, "分析百度热搜数据", 1000.0)
        # 新轮开始: 发 SESSION_START
        _emit_session_start(bus, 2000.0)
        # 新轮无 agent_task (低意图聊天)
        lines = render_main(bus)
        goal_lines = [l for l in lines if "▸ 目标" in str(l)]
        # 修复后: 不应显示旧目标
        assert len(goal_lines) == 0, f"旧目标残留: {goal_lines}"

    def test_new_goal_after_session_start_shows(self) -> None:
        """新 SESSION_START 后, 新 agent_task 正常显示。"""
        bus = _make_bus()
        _emit_session_start(bus, 1000.0)
        _emit_phase(bus, "写一个象棋游戏", 1001.0)
        lines = render_main(bus)
        goal_lines = [l for l in lines if "▸ 目标" in str(l)]
        assert len(goal_lines) >= 1
        assert "写一个象棋游戏" in str(goal_lines[0])

    def test_multiple_session_starts_keep_latest(self) -> None:
        """多次 SESSION_START: 只取最新的之后的 agent_task。"""
        bus = _make_bus()
        _emit_session_start(bus, 1050.0)
        _emit_phase(bus, "任务A", 1100.0)
        _emit_session_start(bus, 1150.0)
        _emit_phase(bus, "任务B", 1200.0)
        # 任务 B 在第二次 session_start 之后, 应显示
        lines = render_main(bus)
        goal_lines = [l for l in lines if "▸ 目标" in str(l)]
        assert len(goal_lines) >= 1
        assert "任务B" in str(goal_lines[0])
        # 旧目标不出现
        for gl in goal_lines:
            assert "任务A" not in str(gl)

    def test_no_session_start_no_goal_if_no_agent_task(self) -> None:
        """无 SESSION_START 且无 agent_task → 无目标行 (正常闲聊场景前置条件)。"""
        bus = _make_bus()
        # 只发 ROUND 事件 (无 agent_task)
        bus.publish(AgentEvent(
            ts=1000.0,
            agent_sid=MAIN_AGENT_SID,
            agent_label="main",
            agent_task="",
            kind=EventKind.ROUND,
            data={"rounds_done": 1, "max_rounds": 10},
        ))
        lines = render_main(bus)
        goal_lines = [l for l in lines if "▸ 目标" in str(l)]
        assert len(goal_lines) == 0
