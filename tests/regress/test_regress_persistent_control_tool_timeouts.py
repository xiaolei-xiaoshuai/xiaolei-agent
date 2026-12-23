# tests/regress/test_regress_persistent_control_tool_timeouts.py
"""缺口② 回归守卫: 持续操控 4 工具的 executor 兜底绳不许落 30s 默认 (2026-11-04)。

根因 (L3b 盘点, orchestrator.py stallMs 对照): tool_executor.TOOL_TIMEOUTS 只显式列了
网络/LLM 类工具 + task/orchestrate 两个子代理工具; 持续操控工具
wait_agent / list_agents / interrupt_agent / followup_task (方案①③, 2026-10-03)
全都不在表里 → 落 DEFAULT_TIMEOUT=30。

现场矛盾: LLM 给 wait_agent 传 timeout_max=600 (默认值) 等后台子代理 mailbox 有更新,
executor 的 30s 兜底绳却先砍 → 「等后台子代理」这个持续操控语义直接废掉,
正常等待 60~600s 的长等待被 30s 绳当挂死处理。

修法 (单一来源, 无裸字面量):
  - wait_agent 是长等待工具 → 接子代理兜底绳 _SUBAGENT_EXECUTOR_GUARD (与 task 同款,
    由 spawn._SUBAGENT_TIMEOUT 派生, 不许裸 900/1020)。
  - list_agents / interrupt_agent / followup_task 是纯内存 mailbox 快控操作 →
    以 read_file 的快控量级为基准 (快 IO 一档), 同样不许落 30s 默认绳。
红线:
  - 4 工具全在 TOOL_TIMEOUTS, 且各自解析值 != DEFAULT_TIMEOUT。
  - wait_agent 的值必须 == task 的兜底绳 (单一来源, 不裸字面量)。
  - 3 个快控工具的值必须 == read_file 的值 (快控基准, 不裸字面量)。
"""
import inspect

from core.multi_agent_v2.agents import tool_executor
from core.multi_agent_v2.agents.subagent.spawn import (
    _SUBAGENT_TIMEOUT, _SUBAGENT_TIMEOUT_MARGIN,
)

# 与 task 同款: 内层+MARGIN 的 handler 外层, 再 +MARGIN = executor 兜底绳
_SUBAGENT_EXECUTOR_GUARD = _SUBAGENT_TIMEOUT + 2 * _SUBAGENT_TIMEOUT_MARGIN
_LONG_WAIT_TOOLS = ("wait_agent",)
_FAST_CTRL_TOOLS = ("list_agents", "interrupt_agent", "followup_task")


class TestPersistentControlToolsInTable:
    """4 个持续操控工具必须显式在 TOOL_TIMEOUTS, 不许落 DEFAULT_TIMEOUT。"""

    def test_wait_agent_explicit(self):
        assert "wait_agent" in tool_executor.TOOL_TIMEOUTS, (
            "wait_agent 不在 TOOL_TIMEOUTS → 落 30s 默认绳, 长等待被误砍 (缺口②主体)")

    def test_fast_ctrl_tools_explicit(self):
        for t in _FAST_CTRL_TOOLS:
            assert t in tool_executor.TOOL_TIMEOUTS, (
                f"{t} 不在 TOOL_TIMEOUTS → 落 30s 默认绳")

    def test_none_fall_to_default(self):
        default = tool_executor.DEFAULT_TIMEOUT
        for t in _LONG_WAIT_TOOLS + _FAST_CTRL_TOOLS:
            got = tool_executor.TOOL_TIMEOUTS.get(t, default)
            assert got != default, (
                f"{t} 解析值 {got} == DEFAULT_TIMEOUT {default}, 等于没设绳")


class TestWaitAgentBoundToSubagentGuard:
    """wait_agent 是长等待, 必须接子代理兜底绳单一来源 (与 task 同款, 不裸字面量)。"""

    def test_wait_agent_equals_task_guard(self):
        assert tool_executor.TOOL_TIMEOUTS["wait_agent"] == _SUBAGENT_EXECUTOR_GUARD, (
            f"wait_agent 应接子代理兜底绳 {_SUBAGENT_EXECUTOR_GUARD}s (与 task 同款), "
            f"实际 {tool_executor.TOOL_TIMEOUTS['wait_agent']}")

    def test_wait_agent_wider_than_default(self):
        assert tool_executor.TOOL_TIMEOUTS["wait_agent"] > tool_executor.DEFAULT_TIMEOUT, (
            "wait_agent 兜底绳必须宽于 30s 默认, 否则等不到子代理出活")

    def test_wait_agent_same_value_as_task(self):
        assert tool_executor.TOOL_TIMEOUTS["wait_agent"] == tool_executor.TOOL_TIMEOUTS["task"], (
            "wait_agent 与 task 同为「等子代理出活」语义, 兜底绳应同源等值")


class TestFastCtrlToolsBoundToReadFileTier:
    """list/interrupt/followup 是快控操作, 值必须 == read_file 的快控量级。"""

    def test_fast_ctrl_equals_read_file(self):
        base = tool_executor.TOOL_TIMEOUTS["read_file"]
        for t in _FAST_CTRL_TOOLS:
            assert tool_executor.TOOL_TIMEOUTS[t] == base, (
                f"{t} 应取 read_file 快控量级 ({base}s), 实际 {tool_executor.TOOL_TIMEOUTS[t]}")


class TestNoBareLiteral:
    """兜底绳值必须由单一来源常量派生, 不许在 dict 里裸写字面量。"""

    def test_wait_agent_derived_not_bare(self):
        src = inspect.getsource(tool_executor)
        # 与 task/orchestrate 同款的单一来源推导不得回归成裸字面量
        assert f'"wait_agent": {_SUBAGENT_EXECUTOR_GUARD}' not in src, (
            "wait_agent 不得裸写字面量 — 须引用子代理兜底绳常量")

    def test_guard_relationship_intact(self):
        # 兜底绳必须仍宽于 handler 外层 (结构化超时错误先返回)
        handler_outer = _SUBAGENT_TIMEOUT + _SUBAGENT_TIMEOUT_MARGIN
        assert tool_executor.TOOL_TIMEOUTS["wait_agent"] > handler_outer, (
            "wait_agent 兜底绳必须宽于 handler 外层, 让正常等待先于兜底绳返回")
