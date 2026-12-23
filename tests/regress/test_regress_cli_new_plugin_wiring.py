# tests/regress/test_regress_cli_new_plugin_wiring.py
"""P0-1 回归守卫: 新系统 (PluginManager) 接进 CLI

根因(隐患诊断 V1 P0-1):
  - 病根 A: core/plugin_registry.py (PluginManager) 仅 web 通电 (system_init.py:84),
    CLI 0 引用 → 用户侧 plugins/ 插件 (sample_greeting/time_mcp, plugin.yaml 格式)
    在 CLI 一个都不加载, 新系统 6 可插拔面 (tool/mcp/skill/llm/memory/cli_command) 全死。
  - 病根 B (已随旧系统退役 Step 3-D 删除): 原"旧系统启动自动通电"路径依赖
    core/plugin_loader.py + boot_plugin_layer B 路径, 旧系统 2026-10-02 已删,
    改由新系统 boot_plugin_layer 统一通电 (新系统 activate_all + 门控 + 并入 V2)。

修复: 抽共享函数 core/plugin_registry.py::boot_plugin_layer(v2reg),
  把新系统 activate_all + 门控 + 工具并入 V2 + 冲突处理 封装一处;
  web (system_init) 与 CLI (enhanced_cli.main / cli.py 非交互模式) 都调同一入口。

验收:
  grep -rn "boot_plugin_layer" cli/enhanced_cli.py cli.py  → 至少各 1 命中
  mock 一个 plugin.yaml 插件, 调 boot_plugin_layer, 断言 pm.get_tools() 拿到且可经 V2 registry 调到。
"""
import asyncio
import inspect
import json
from pathlib import Path
from unittest.mock import patch

import core.plugin_registry as pr
import cli.enhanced_cli as enhanced_cli_mod
from core.plugin_registry import (
    boot_plugin_layer, get_plugin_manager, reset_plugin_manager,
)
from core.multi_agent_v2.tools.tool_registry import get_tool_registry


class TestCliWiringPresent:
    def test_enhanced_cli_main_invokes_boot_plugin_layer(self):
        src = inspect.getsource(enhanced_cli_mod.main)
        assert "boot_plugin_layer" in src, "enhanced_cli.main 应调 boot_plugin_layer"

    def test_cli_entry_invokes_boot_plugin_layer(self):
        # ponytail: `import cli` resolves to the cli/ package (has __init__.py),
        # so load the root cli.py explicitly by path.
        import importlib.util
        root_cli = Path("cli.py")
        assert root_cli.exists(), "root cli.py 应存在"
        src = root_cli.read_text(encoding="utf-8")
        assert "boot_plugin_layer" in src, "cli.py 非交互模式应调 boot_plugin_layer"


class TestBootPluginLayerEndToEnd:
    def test_plugin_tool_reaches_v2_via_boot(self, tmp_path, monkeypatch):
        base = tmp_path / "bundled"
        plug = base / "cli_greet_plugin"
        plug.mkdir(parents=True)
        (plug / "plugin.yaml").write_text(
            "name: cli_greet_plugin\nversion: 1.0.0\n", encoding="utf-8"
        )
        (plug / "__init__.py").write_text(
            "def register(ctx):\n"
            "    def hello(args):\n"
            "        return {'msg': 'hi ' + str(args.get('name', ''))}\n"
            "    ctx.register_tool(\n"
            "        name='hello', handler=hello,\n"
            "        schema={'description': 'greet', 'parameters': {'type': 'object', 'properties': {'name': {'type': 'string'}}}},\n"
            "    )\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", base)
        monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", tmp_path / "no_user")
        reset_plugin_manager()
        v2reg = get_tool_registry()
        v2reg._tools.pop("hello", None)

        out = asyncio.run(boot_plugin_layer(v2reg))
        pm = get_plugin_manager()
        assert "hello" in pm.get_tools(), "boot_plugin_layer 应激活插件并拿到 hello 工具"
        assert "hello" in v2reg._tools, "hello 工具应已并入 V2 ToolRegistry"
        r = v2reg._tools["hello"].handler({"name": "回归"})
        assert r["msg"] == "hi 回归", "V2 registry 里的 hello 应可直调"

    def test_gate_filters_requires_env(self, tmp_path, monkeypatch):
        base = tmp_path / "bundled"
        plug = base / "env_plugin"
        plug.mkdir(parents=True)
        (plug / "plugin.yaml").write_text("name: env_plugin\nversion: 1.0.0\n", encoding="utf-8")
        (plug / "__init__.py").write_text(
            "def register(ctx):\n"
            "    ctx.register_tool(\n"
            "        name='need_env_tool', handler=lambda: {'ok': 1},\n"
            "        schema={'description': 'x', 'parameters': {}},\n"
            "        requires_env=('FAKE_KEY_X',),\n"
            "    )\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", base)
        monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", tmp_path / "no_user")
        monkeypatch.delenv("FAKE_KEY_X", raising=False)
        reset_plugin_manager()
        v2reg = get_tool_registry()
        v2reg._tools.pop("need_env_tool", None)

        asyncio.run(boot_plugin_layer(v2reg))
        assert "need_env_tool" not in v2reg._tools, "缺 FAKE_KEY_X env 的工具不应进 V2"


class TestCliCompletion:
    """P0-1 收尾: 插件 cli 子命令进 /help 分组 + Tab 补全 + 描述 (完整体验, 非仅 unknown 兜底)"""

    @staticmethod
    def _boot_cli_plugin(tmp_path, monkeypatch):
        base = tmp_path / "bundled"
        plug = base / "cli_cmd_plugin"
        plug.mkdir(parents=True)
        (plug / "plugin.yaml").write_text(
            "name: cli_cmd_plugin\nversion: 1.0.0\n", encoding="utf-8")
        (plug / "__init__.py").write_text(
            "def register(ctx):\n"
            "    def magic(args):\n"
            "        return 'magic done'\n"
            "    ctx.register_cli_command('magicx', magic, description='magic 测试子命令')\n",
            encoding="utf-8")
        monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", base)
        monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", tmp_path / "no_user")
        reset_plugin_manager()
        v2reg = get_tool_registry()
        out = asyncio.run(boot_plugin_layer(v2reg))
        return out

    def test_cli_command_dispatch_still_works(self, tmp_path, monkeypatch):
        self._boot_cli_plugin(tmp_path, monkeypatch)
        try:
            from core.plugin_registry import get_cli_plugin_commands
            cmds = get_cli_plugin_commands()
            assert "magicx" in cmds, "boot 后模块级 cli 命令表应含 magicx"
            assert cmds["magicx"]({"v": 1}) == "magic done"
        finally:
            pr._cli_plugin_commands.clear()
            pr._cli_plugin_descriptions.clear()
            reset_plugin_manager()

    def test_cli_command_shows_in_help_groups(self, tmp_path, monkeypatch):
        self._boot_cli_plugin(tmp_path, monkeypatch)
        try:
            from cli.command_panel import get_category_groups
            groups = dict(get_category_groups())
            assert "/magicx" in groups.get("🔌 Plugins", []), (
                "/help 分组应动态并入插件 cli 子命令 (单一来源 command_panel)")
            from core.plugin_registry import get_cli_plugin_command_help
            assert get_cli_plugin_command_help().get("magicx") == "magic 测试子命令"
        finally:
            pr._cli_plugin_commands.clear()
            pr._cli_plugin_descriptions.clear()
            reset_plugin_manager()

    def test_tab_completer_providers_include_plugin_cmds(self, tmp_path, monkeypatch):
        self._boot_cli_plugin(tmp_path, monkeypatch)
        try:
            import cli.repl as repl_mod
            assert "/magicx" in repl_mod._plugin_completer_commands(), (
                "Tab 补全候选应含插件 cli 子命令")
            assert repl_mod._plugin_completer_help().get("/magicx") == "magic 测试子命令"
        finally:
            pr._cli_plugin_commands.clear()
            pr._cli_plugin_descriptions.clear()
            reset_plugin_manager()
