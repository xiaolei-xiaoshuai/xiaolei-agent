# tests/regress/test_regress_plugin_later_wins_boot.py
"""P1-5 回归守卫: boot_plugin_layer 工具注册走 ToolRegistry.register (单一来源)

根因 (审计 C-1): boot_plugin_layer 直接写 v2reg._tools[name] (私有属性),
绕过 ToolRegistry.register(overwrite_policy="refuse_builtin") 的冲突判定,
与 register 路径双份逻辑易漂移。

修复: boot_plugin_layer 把非冲突工具收集进 _td_map 一次性交 register(refuse_builtin),
插件间同名冲突项 (_over) 交 register(overwrite) 保证 later-wins 语义 (必须实际写入,
refuse_builtin 会拒绝非内置覆盖, 导致 _over 日志打了 WARNING 却没写入)。

治本: 冲突判定单一来源 (ToolRegistry.register), boot 路径与 register 路径行为一致。
"""
import asyncio
from typing import Any, Dict, Optional

from core.multi_agent_v2.tools.tool_registry import (
    ToolRegistry, ToolDefinition, SERVER_BUILTIN,
)
import core.plugin_registry as pr


def _make_v2reg_with_builtin_and_plugin() -> ToolRegistry:
    reg = ToolRegistry()
    # 内置工具 (server==__builtin__ 且 tags 不含 plugin)
    reg._tools["write_file"] = ToolDefinition(
        name="write_file", server=SERVER_BUILTIN, tags=["file", "write"],
        description="内置写文件", parameters={},
    )
    # 已有插件工具 (tags 含 plugin) — later-wins 目标
    reg._tools["my_plug_tool"] = ToolDefinition(
        name="my_plug_tool", server=SERVER_BUILTIN, tags=["plugin"],
        description="旧插件版本", parameters={},
    )
    return reg


def _stub_plugin_manager(monkeypatch):
    """构造一个返回 2 个工具的 PluginManager 桩: 1 撞内置 + 1 撞已有插件"""
    class _Reg:
        pass

    reg1 = _Reg()
    reg1.name = "write_file"
    reg1.schema = {"description": "插件顶内置", "parameters": {}}
    reg1.handler = lambda **_: "plugin-a"
    reg1.check_fn = None
    reg1.requires_env = ()
    reg1.gate_pass = None
    reg1.source_plugin = "pluginA"

    reg2 = _Reg()
    reg2.name = "my_plug_tool"
    reg2.schema = {"description": "新插件覆盖", "parameters": {}}
    reg2.handler = lambda **_: "plugin-b"
    reg2.check_fn = None
    reg2.requires_env = ()
    reg2.gate_pass = None
    reg2.source_plugin = "pluginB"

    class _PM:
        def discover(self, force=False):
            return {}

        def activate_all(self):
            return {}

        def get_state(self):
            return {}

        def get_tools(self):
            return {"write_file": reg1, "my_plug_tool": reg2}

        def get_cli_commands(self):
            return {}

        def get_cli_command_help(self):
            return {}

        def get_mcp_servers(self):
            return {}

        def get_skill_providers(self):
            return []

        def get_llm_profiles(self):
            return {}

        def get_memory_providers(self):
            return []

    monkeypatch.setattr(pr, "get_plugin_manager", lambda **_: _PM())
    # monkeypatch _run_plugin_gate 让两个工具都通过门控
    monkeypatch.setattr(pr, "_run_plugin_gate", lambda _r: True)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class TestBootLaterWins:
    def test_boot_writes_later_wins_and_refuses_builtin(self, monkeypatch):
        v2reg = _make_v2reg_with_builtin_and_plugin()
        _stub_plugin_manager(monkeypatch)
        out = _run(pr.boot_plugin_layer(v2reg))

        # 1) 撞内置 → 被拒绝, 内置保留
        assert v2reg._tools["write_file"].tags == ["file", "write"], \
            "内置 write_file 不应被插件顶掉"
        assert "write_file" in out["conflicts"], \
            "撞内置应记入 conflicts"

        # 2) 撞已有插件 → later-wins 实际写入 (描述变了)
        assert v2reg._tools["my_plug_tool"].description == "新插件覆盖", \
            "插件间同名必须 later-wins 实际写入, 不能只打 WARNING"

    def test_boot_tools_out_reflects_writes(self, monkeypatch):
        v2reg = _make_v2reg_with_builtin_and_plugin()
        _stub_plugin_manager(monkeypatch)
        out = _run(pr.boot_plugin_layer(v2reg))
        # out["tools"] 只含实际写入的 (撞内置的 write_file 不应在出参里)
        assert "my_plug_tool" in out["tools"]
        assert "write_file" not in out["tools"], \
            "被拒绝覆盖的内置工具不应进 out['tools']"
