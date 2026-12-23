# tests/regress/test_regress_task_schema_single_source.py
"""决策点 B 回归守卫 — task/orchestrate schema 双注册路径单源

诊断: task/orchestrate 在两处各有一份注册定义, 参数集不同源:
  1. tool_registry._SANDBOX_TOOL_DEFS 手写皮肤 — task 仅
     {subagent_type, description, prompt} 3 参数 + legacy handler
     (不消费 task_id/background/timeout/allow_recursion/fork_turns);
  2. tool_handler.get_task_tool_def/get_orchestrate_tool_def 权威全参 def
     (8 参数 + 消费全部参数的 full-path handler)。
discover_all (启动, system_init) 与 register_subagent_tools (每 run,
unified_agent) 双路径均 first-wins 注册 → 任一顺序都可能让
get_handler 向 LLM 暴露 3 参数皮肤 + schema↔handler 错配。

修复: _SANDBOX_TOOL_DEFS 的 task/orchestrate 条目直接由权威 getter 构造
(lazy import), schema 与 handler 同源; 两种注册顺序下有效 schema 均为全参。
"""
import asyncio

import pytest


def _param_keys(td) -> set:
    return set(td.parameters.get("properties", {}))


def _auth_task():
    from core.multi_agent_v2.agents.subagent.tool_handler import get_task_tool_def
    return get_task_tool_def()


def _auth_orch():
    from core.multi_agent_v2.agents.subagent.tool_handler import get_orchestrate_tool_def
    return get_orchestrate_tool_def()


def _defs_entry(name: str):
    from core.multi_agent_v2.tools.tool_registry import _SANDBOX_TOOL_DEFS
    matches = [t for t in _SANDBOX_TOOL_DEFS if t.name == name]
    assert len(matches) == 1, f"_SANDBOX_TOOL_DEFS 应恰有 1 个 {name}, 实际 {len(matches)}"
    return matches[0]


class TestSandboxDefsSingleSource:
    """_SANDBOX_TOOL_DEFS 条目必须与 tool_handler 权威 def 同源"""

    def test_task_entry_has_all_authoritative_params(self):
        missing = _param_keys(_auth_task()) - _param_keys(_defs_entry("task"))
        assert not missing, (
            f"_SANDBOX_TOOL_DEFS 的 task schema 缺权威参数: {sorted(missing)}"
        )

    def test_orchestrate_entry_has_all_authoritative_params(self):
        missing = _param_keys(_auth_orch()) - _param_keys(_defs_entry("orchestrate"))
        assert not missing, (
            f"_SANDBOX_TOOL_DEFS 的 orchestrate schema 缺权威参数: {sorted(missing)}"
        )

    def test_task_schema_and_handler_same_source(self):
        from core.multi_agent_v2.tools.tool_registry import _HANDLER_MAP
        auth = _auth_task()
        assert _defs_entry("task").handler is auth.handler, \
            "task 条目 handler 必须与 get_task_tool_def().handler 同一对象"
        assert _HANDLER_MAP["task"] is auth.handler, \
            "_HANDLER_MAP (get_handler 首选来源) 的 task 必须同源"

    def test_orchestrate_schema_and_handler_same_source(self):
        from core.multi_agent_v2.tools.tool_registry import _HANDLER_MAP
        auth = _auth_orch()
        assert _defs_entry("orchestrate").handler is auth.handler, \
            "orchestrate 条目 handler 必须与 get_orchestrate_tool_def().handler 同一对象"
        assert _HANDLER_MAP["orchestrate"] is auth.handler, \
            "_HANDLER_MAP (get_handler 首选来源) 的 orchestrate 必须同源"


class TestBothRegistrationOrders:
    """两种注册顺序下, 有效注册 schema + dispatch handler 均为权威全参 def"""

    @staticmethod
    def _fresh_registry(monkeypatch):
        import core.multi_agent_v2.tools.tool_registry as tr
        reg = tr.ToolRegistry()
        # 本守卫只关心内置注册路径 — 跳过 MCP stub 发现 (无网络/无配置读取)
        reg._mcp_explored = True
        # register_subagent_tools 经 get_tool_registry() 落到模块级单例 → 指到 fresh 实例
        monkeypatch.setattr(tr, "_registry", reg)
        return reg, tr

    @staticmethod
    def _discover(reg):
        asyncio.run(reg.discover_all())

    @staticmethod
    def _assert_effective(reg):
        from core.multi_agent_v2.agents.subagent.tool_handler import (
            get_orchestrate_tool_def,
            get_task_tool_def,
        )
        for auth in (get_task_tool_def(), get_orchestrate_tool_def()):
            td = reg._tools.get(auth.name)
            assert td is not None, f"{auth.name} 未注册"
            missing = _param_keys(auth) - _param_keys(td)
            assert not missing, f"{auth.name} 有效 schema 缺参: {sorted(missing)}"
            assert td.handler is auth.handler, \
                f"{auth.name} 注册 handler 与权威 def 不同源"
            assert reg.get_handler(auth.name) is auth.handler, \
                f"get_handler({auth.name}) 未返回权威 handler (schema↔handler 错配)"

    def test_discover_all_first_then_register_subagent_tools(self, monkeypatch):
        """顺序 1: 启动 discover_all 先落 _SANDBOX_TOOL_DEFS, 后跑注册守卫"""
        reg, _ = self._fresh_registry(monkeypatch)
        self._discover(reg)
        from core.multi_agent_v2.agents.subagent.tool_handler import (
            register_subagent_tools,
        )
        register_subagent_tools()
        self._assert_effective(reg)

    def test_register_subagent_tools_first_then_discover_all(self, monkeypatch):
        """顺序 2: 每 run 的 register_subagent_tools 先注册, 后跑 discover_all"""
        reg, _ = self._fresh_registry(monkeypatch)
        from core.multi_agent_v2.agents.subagent.tool_handler import (
            register_subagent_tools,
        )
        register_subagent_tools()
        self._discover(reg)
        self._assert_effective(reg)
