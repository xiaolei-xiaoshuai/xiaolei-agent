# tests/regress/test_regress_plugin_wiring.py
"""plugin_registry 生产入口接线 回归守卫

问题(V2 审计 4B.5): core/plugin_registry.py (440 行, 三通道 discover/
activate/6 个可插拔面) 生产入口(main.py / system_init.py) 0 行调用
get_plugin_manager() — 纯孤儿模块, sample_greeting/time_mcp 从未真正加载,
插件系统"设计了但没通电"。

修复: SystemInitializer._step_init_dispatcher_and_plugins 调
pm.activate_all() + 插件工具并入 V2 ToolRegistry(register(dict))。

治本: 插件面通电, 用户侧 plugins/ 目录的插件 LLM 真正可见可调。
"""

import inspect

import core.engine.system_init as si_mod
from core.plugin_registry import get_plugin_manager, reset_plugin_manager
from core.multi_agent_v2.tools.tool_registry import (
    get_tool_registry, ToolDefinition, SERVER_BUILTIN,
)


class TestWiringPresent:
    def test_system_init_invokes_plugin_manager(self):
        """system_init 源码里必须有 boot_plugin_layer 调用(防孤儿回归)

        P0-1 重构: activate_all 抽到共享函数 boot_plugin_layer (web + CLI 共用),
        system_init 不再直接调 activate_all — 断言改为引用 boot_plugin_layer。
        语义迁移注明: 原断言 'activate_all' in src → 现 'boot_plugin_layer' in src
        (boot_plugin_layer 内部仍调 pm.activate_all(), 见 plugin_registry.py)。
        """
        src = inspect.getsource(si_mod.SystemInitializer._step_init_dispatcher_and_plugins)
        assert "boot_plugin_layer" in src, "system_init 应调 boot_plugin_layer 通电 (内部含 activate_all)"
        assert "get_plugin_manager" in src, "system_init 应引用 get_plugin_manager"

    def test_plugin_tools_reach_v2_registry(self, tmp_path, monkeypatch):
        """插件工具应能经 ToolDefinition(dict) 注册进 V2 主工具链

        2026-11-10 迁移: 仓库 plugins/ 退役 (用户目录是唯一来源), 原断言
        "至少激活 1 个 bundled 插件 (sample_greeting)" 的对象已不存在 →
        改为 tmp 目录造一个 greet 插件, 守同一条链路: 插件 register_tool
        → PluginManager.get_tools() → ToolDefinition → V2 ToolRegistry 可直调。
        """
        import core.plugin_registry as pr
        user = tmp_path / "user"
        d = user / "greet_probe"
        d.mkdir(parents=True)
        (d / "plugin.yaml").write_text(
            'name: greet_probe\nversion: "1.0"\ndescription: wiring probe\n'
            'pip_dependencies: []\nhooks: []\n', encoding="utf-8")
        (d / "__init__.py").write_text('''
def _greet(args):
    return {"greeting": f"你好, {args.get('name', '')}!"}


def register(ctx):
    ctx.register_tool(
        name="greet",
        handler=_greet,
        schema={"description": "greet probe",
                "parameters": {"type": "object", "properties": {"name": {"type": "string"}}}},
        toolset="misc",
    )
''', encoding="utf-8")
        monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", tmp_path / "bundled")
        monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", user)
        reset_plugin_manager()
        pm = get_plugin_manager()
        results = pm.activate_all()
        assert any(results.values()), "至少应激活 1 个插件 (greet_probe)"

        tools = pm.get_tools()
        v2reg = get_tool_registry()
        tds = {
            name: ToolDefinition(
                name=name, server=SERVER_BUILTIN, tags=["plugin"],
                description=reg.schema.get("description", name),
                parameters=reg.schema.get("parameters", {"type": "object", "properties": {}}),
                handler=reg.handler,
            )
            for name, reg in tools.items()
        }
        assert tds, "插件工具面为空 — register_tool 未生效"
        v2reg.register(tds)
        assert set(tds.keys()) <= set(v2reg._tools.keys()), "插件工具应已进 V2 注册表"
        greet = v2reg._tools.get("greet")
        assert greet is not None, "greet 插件工具应已进 V2 注册表"
        out = greet.handler({"name": "回归测试"})
        assert "回归测试" in out["greeting"], "greet 插件工具应可直调"
        # 清理: 不污染其他测试的全局 registry
        for name in tds:
            v2reg._tools.pop(name, None)
