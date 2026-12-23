# tests/regress/test_regress_plugin_gate_enforced.py
"""P1-1 回归守卫: 插件门控字段 (check_fn/requires_env) 真正消费

根因(隐患诊断 V1 P1-1): PluginContext.register_tool(check_fn, requires_env) 明明
收了 reachability 门控字段, 但 system_init.py:93-109 把它塞进 V2 时只读
schema.description/parameters, 没读 check_fn/requires_env — 缺环境变量时该禁用的
工具照样暴露给 LLM。注册了门控却不通电 = 假安全。

修复: boot_plugin_layer 组 _plugin_tds 前, 对每个插件工具跑 _run_plugin_gate:
  check_fn 给了且返回 False → 跳过; requires_env 有且 env 缺失 → 跳过 + log。
  落点: core/plugin_registry.py _run_plugin_gate + boot_plugin_layer 过滤。

治本: 门控字段真正通电, 缺 env/不可达的工具不暴露给 LLM。

验收:
  写一个 requires_env=["FAKE_KEY_X"] 的插件, 没设该 env 时工具不出现在 V2 工具列表;
  check_fn 返回 False 的工具同样不出现。
"""
import asyncio
import inspect

import core.plugin_registry as pr
from core.plugin_registry import (
    boot_plugin_layer, _run_plugin_gate, ToolRegistration,
    reset_plugin_manager,
)
from core.multi_agent_v2.tools.tool_registry import get_tool_registry


class TestGateEnforced:
    def test_gate_source_consumes_both_fields(self):
        """_run_plugin_gate 应同时消费 check_fn 与 requires_env 两字段"""
        src = inspect.getsource(_run_plugin_gate)
        assert "check_fn" in src, "门控应消费 check_fn"
        assert "requires_env" in src, "门控应消费 requires_env"

    def test_requires_env_missing_skips_tool(self, tmp_path, monkeypatch):
        base = tmp_path / "bundled"
        plug = base / "gate_plugin"
        plug.mkdir(parents=True)
        (plug / "plugin.yaml").write_text("name: gate_plugin\nversion: 1.0.0\n", encoding="utf-8")
        (plug / "__init__.py").write_text(
            "def register(ctx):\n"
            "    ctx.register_tool(\n"
            "        name='gated_tool', handler=lambda: {'ok': 1},\n"
            "        schema={'description': 'x', 'parameters': {}},\n"
            "        requires_env=('FAKE_GATE_KEY',),\n"
            "    )\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", base)
        monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", tmp_path / "no_user")
        monkeypatch.delenv("FAKE_GATE_KEY", raising=False)
        reset_plugin_manager()
        v2reg = get_tool_registry()
        v2reg._tools.pop("gated_tool", None)
        asyncio.run(boot_plugin_layer(v2reg))
        assert "gated_tool" not in v2reg._tools, "缺 FAKE_GATE_KEY 的门控工具不应进 V2"

    def test_requires_env_present_allows_tool(self, tmp_path, monkeypatch):
        base = tmp_path / "bundled"
        plug = base / "gate_plugin2"
        plug.mkdir(parents=True)
        (plug / "plugin.yaml").write_text("name: gate_plugin2\nversion: 1.0.0\n", encoding="utf-8")
        (plug / "__init__.py").write_text(
            "def register(ctx):\n"
            "    ctx.register_tool(\n"
            "        name='gated_tool2', handler=lambda: {'ok': 1},\n"
            "        schema={'description': 'x', 'parameters': {}},\n"
            "        requires_env=('FAKE_GATE_KEY',),\n"
            "    )\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", base)
        monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", tmp_path / "no_user")
        monkeypatch.setenv("FAKE_GATE_KEY", "secret")
        reset_plugin_manager()
        v2reg = get_tool_registry()
        v2reg._tools.pop("gated_tool2", None)
        asyncio.run(boot_plugin_layer(v2reg))
        assert "gated_tool2" in v2reg._tools, "env 满足时门控工具应进 V2"

    def test_check_fn_false_skips_tool(self):
        """check_fn 返回 False 的工具不注册 (直测 _run_plugin_gate)"""
        reg = ToolRegistration(
            name="check_fail", handler=lambda: {}, schema={},
            check_fn=lambda: False,
        )
        assert _run_plugin_gate(reg) is False, "check_fn 返回 False 应跳过"
        reg_ok = ToolRegistration(
            name="check_ok", handler=lambda: {}, schema={},
            check_fn=lambda: True,
        )
        assert _run_plugin_gate(reg_ok) is True, "check_fn 返回 True 应放行"
