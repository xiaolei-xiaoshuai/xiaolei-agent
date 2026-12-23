"""TUI P3 两项 — 意图步骤人话名 + orchestrate 失败聚合摘要 — 回归守卫 (2026-10-18)。

对照设计稿 §1:
  1. intent 步骤名质量: _tool_block 头行 fallback 链现在是 `intent → 裸工具名`,
     intent 缺失时用户看到 "✓ read_file" — 与 events.args_summary() 已有的
     确定性人话名 (读 x/y.md / 抓取 example.com) 品质线不符。改为
     `intent → args_summary → 裸工具名` 三级链 (args_summary 是 TOOL_START
     事件的确定性英文→中文人话, 实跑管线恒有)。
  2. orchestrate 失败聚合: 设计稿缺陷③ — "4 个子代理全灭, 失败原因埋在滚动
     日里, 要往上翻很远才知道 0/4"。orchestrate tool_end 方块下方直接挂一行
     聚合 `└ ✗3 · 硬杀2 + 超时1` (从编排骨牌状态算, 零事件面添加)。

守卫: 修前红 / 修后绿。
"""
import time

from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent, AgentEventBus, EventKind, MAIN_AGENT_SID)

import cli.fleet_view as fv


def _text(lines) -> list:
    return ["".join(t for _, t in seg) for seg in lines]


def _ev(bus, sid, kind, data, label="", task=""):
    bus.publish(AgentEvent(1.0 + bus._recent.__len__() * 0.1, sid,
                           label or sid[:6], task, kind, data))


class TestIntentFallbackChain:
    """1. intent 缺失 → args_summary 人话名 (不再裸英文工具名)。"""

    def test_block_head_uses_args_summary_when_no_intent(self):
        bus = AgentEventBus()
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_START,
            {"tool": "read_file", "args_summary": "读 a/b.md"})
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_END,
            {"tool": "read_file", "ok": True, "result_summary": "200 行"})
        joined = "\n".join(_text(fv.render_main(bus)))
        assert "✓ 读 a/b.md" in joined, f"头行应用 args_summary 人话名: {joined!r}"
        assert "✓ read_file" not in joined

    def test_intent_still_wins(self):
        bus = AgentEventBus()
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_START,
            {"tool": "read_file", "args_summary": "读 a/b.md", "intent": "读配置确认数值"})
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_END,
            {"tool": "read_file", "ok": True, "result_summary": "200 行"})
        joined = "\n".join(_text(fv.render_main(bus)))
        assert "✓ 读配置确认数值" in joined

    def test_no_args_summary_falls_to_tool_name(self):
        bus = AgentEventBus()
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_START, {"tool": "weird_tool"})
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_END,
            {"tool": "weird_tool", "ok": True, "result_summary": "ok"})
        joined = "\n".join(_text(fv.render_main(bus)))
        assert "weird_tool" in joined


class TestOrchFailureAggregate:
    """2. orchestrate tool_end 方块下挂一行编排结果聚合。"""

    def _agg_bus(self):
        bus = AgentEventBus()
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_START,
            {"tool": "orchestrate", "args_summary": "派 4 子代理", "intent": "编排 4 子代理"})
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_END,
            {"tool": "orchestrate", "ok": False, "result_summary": "0/4 成功"})
        # 失败 error 文本按真实契约走 RESULT 事件落卡 (STATE 不携 error)
        specs = [
            ("completed", True, ""),
            ("error", False, "轮次超 15 middleware_kill_plan 硬杀"),
            ("error", False, "轮次超 15 middleware_kill_plan 硬杀"),
            ("idle_timeout", False, "超时, 保留 partial rounds=1"),
        ]
        sid_seq = [f"sid{i}.{i:04x}" for i in range(4)]
        for (st, ok, err), sid in zip(specs, sid_seq):
            _ev(bus, sid, EventKind.STATE,
                {"state": "running",
                 "orch": {"batch": "b1", "task_id": sid[:2]}})
            _ev(bus, sid, EventKind.RESULT,
                {"success": ok, "state": st, "error": err})
        return bus

    def test_aggregate_row_attached(self):
        joined = "\n".join(_text(fv.render_main(self._agg_bus())))
        assert "└" in joined and "硬杀2" in joined and "超时1" in joined, \
            f"orchestrate 块应有失败聚合行: {joined[:600]!r}"

    def test_no_orch_cards_no_aggregate(self):
        bus = AgentEventBus()
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_START,
            {"tool": "echo_shell", "args_summary": "x"})
        _ev(bus, MAIN_AGENT_SID, EventKind.TOOL_END,
            {"tool": "echo_shell", "ok": True, "result_summary": "y"})
        joined = "\n".join(_text(fv.render_main(bus)))
        assert "└ ✗" not in joined, "无编排骨牌时不挂聚合行"

    def test_aggregate_counts_running(self):
        bus = self._agg_bus()
        _ev(bus, "sid5.5555", EventKind.STATE,
            {"state": "running", "orch": {"batch": "b1", "task_id": "t9"}})
        joined = "\n".join(_text(fv.render_main(bus)))
        assert "●1" in joined
    def test_helper_pure_read(self):
        """聚合只读快照 — 连续两次结果一致 (无副作用)。"""
        from cli.fleet_view import orch_failure_summary
        bus = self._agg_bus()
        a = orch_failure_summary(bus)
        b = orch_failure_summary(bus)
        assert a == b and a, "聚合结果须纯读且可复现"
