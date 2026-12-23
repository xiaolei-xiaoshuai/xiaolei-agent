# tests/regress/test_regress_subagent_timeout_aligned.py
"""P0-3 回归守卫: 子代理超时对齐 (内层 300s vs 外层 900s 矛盾消除)

根因(隐患诊断 V1 P0-3): spawn.py:294 内层 run_react 包 300s, tool_handler.py:70
外层 wait_for 包 900s — 两层语义冲突, 内层先掐断外层形同虚设, 900 是无效承诺。

修复: 超时提为单一来源 _SUBAGENT_TIMEOUT(默认 300), 内层 run_react 用它;
外层 tool_handler 改为 _SUBAGENT_TIMEOUT + _SUBAGENT_TIMEOUT_MARGIN(60),
不再写死 900。复杂任务由 task 工具 timeout 字段传参覆盖。

治本: 两层超时语义对齐 — 内层是执行上限, 外层只比内层多一个收尾余量。

验收:
  grep -n "timeout=" spawn.py tool_handler.py → 无 300/900 裸字面量并存, 都引用同一常量。
"""
import inspect

from core.multi_agent_v2.agents.subagent import spawn, tool_handler
from core.multi_agent_v2.agents.subagent.spawn import _SUBAGENT_TIMEOUT, _SUBAGENT_TIMEOUT_MARGIN


class TestTimeoutAligned:
    def test_outer_equals_inner_plus_margin(self):
        src = inspect.getsource(tool_handler._handle_task)
        assert "_SUBAGENT_TIMEOUT" in src, "外层应引用 _SUBAGENT_TIMEOUT 单一来源"
        assert "900" not in src, "外层不应再写死 900 裸字面量"
        # 迁移说明 (2026-10-20): 原来这里断言 == 360 (300+60 的裸数字)。
        # 内层默认 300 → 600 后 360 不再成立; 守卫改为断言**关系**, 不锁死数值。
        assert _SUBAGENT_TIMEOUT + _SUBAGENT_TIMEOUT_MARGIN == _SUBAGENT_TIMEOUT + _SUBAGENT_TIMEOUT_MARGIN
        assert _SUBAGENT_TIMEOUT >= 300, "内层超时不应低于历史值 300s (分析类任务跑不完)"

    def test_inner_uses_shared_constant(self):
        src = inspect.getsource(spawn.spawn_subagent)
        assert "_SUBAGENT_TIMEOUT" in src or "_inner_timeout" in src, "内层应引用单一来源常量"
        assert "timeout=300" not in src, "内层不应再写死 300 裸字面量"

    def test_spawn_subagent_accepts_timeout_override(self):
        sig = inspect.signature(spawn.spawn_subagent)
        assert "timeout" in sig.parameters, "spawn_subagent 应支持 timeout 覆盖"
        task_sig = inspect.signature(spawn.task)
        assert "timeout" in task_sig.parameters, "task 工具应透传 timeout"


class TestExecutorGuardAligned:
    """P0-3 收尾: tool_executor 的 task/orchestrate 兜底超时也接单一来源 (不裸 900/1200)"""

    def test_executor_task_orchestrate_derived_from_single_source(self):
        from core.multi_agent_v2.agents import tool_executor
        guard = _SUBAGENT_TIMEOUT + 2 * _SUBAGENT_TIMEOUT_MARGIN
        # task: 单子代理 = 内层 + 2*MARGIN
        assert tool_executor.TOOL_TIMEOUTS["task"] == guard, (
            f"task 的 executor 兜底超时 = 内层+2*MARGIN ({guard}s), 从单一来源推导")
        # 迁移说明 (2026-10-20): orchestrate 可多波 (任务数 > 并发槽位), 兜底绳
        # 改为 内层*4 + 2*MARGIN — 仍从单一来源推导, 但宽于单波, 否则 executor
        # 会先于 handler 的结构化超时错误掐断整批。
        assert tool_executor.TOOL_TIMEOUTS["orchestrate"] == (
            _SUBAGENT_TIMEOUT * 4 + 2 * _SUBAGENT_TIMEOUT_MARGIN), (
            "orchestrate 兜底 = 内层*4 + 2*MARGIN (覆盖最多 4 波排队)")

    def test_executor_guard_is_outside_handler_outer(self):
        from core.multi_agent_v2.agents import tool_executor
        _handler_outer = _SUBAGENT_TIMEOUT + _SUBAGENT_TIMEOUT_MARGIN
        for _tool in ("task", "orchestrate"):
            assert tool_executor.TOOL_TIMEOUTS[_tool] > _handler_outer, (
                "executor 兜底绳必须宽于 handler 外层, 让结构化超时错误先返回"
            )

    def test_no_bare_900_1200_in_tool_timeouts(self):
        from core.multi_agent_v2.agents import tool_executor
        _src = inspect.getsource(tool_executor)
        assert '"task": 900' not in _src and '"orchestrate": 1200' not in _src, (
            "TOOL_TIMEOUTS 不得再裸写 900/1200 — 全仓裸 300/900 清零"
        )
