"""回归守卫: /mcp 面板 MCP 单源=插件 (2026-10-22 收敛).

背景: 精选库 known_mcp_servers.json 已删, /mcp 面板里 6 个硬编码快捷连接
(the-agency/fun-mcp/...) 连的都是已删条目, smart_connect 必失败 = 纯噪音。
旧 /mcp register 还写 config/mcp_custom_servers.json 第二来源 (不被
discover_all 热展开吃掉), 与 "MCP 单源=插件" 矛盾。

本守卫锁定:
  1. 死快捷连接名字不再出现在 /mcp 面板源码 (防复活)
  2. /mcp register 生成插件目录 (plugin.yaml + register(ctx)), 不写 json
  3. 死文件 cli/mcp_handler.py (旧 MCPHandler, 零 import) 不再存在
"""
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MCP_HANDLER = _REPO_ROOT / "cli" / "handlers" / "mcp_handler.py"


class TestDeadQuickConnectGone:
    """6 个指向已删精选库条目的硬编码快捷连接不得复活。"""

    @pytest.mark.parametrize("dead_name", [
        "the-agency", "fun-mcp", "weather-mcp",
        "calculator-mcp", "file-ops-mcp", "text-processing-mcp",
    ])
    def test_dead_server_names_absent(self, dead_name):
        src = _MCP_HANDLER.read_text(encoding="utf-8")
        assert dead_name not in src, (
            f"死快捷连接 {dead_name} (精选库已删, smart_connect 必失败) "
            f"不应出现在 /mcp 面板"
        )

    def test_dead_dispatch_keys_absent(self):
        """dispatcher 里不得再注册 6 个死子命令。"""
        src = _MCP_HANDLER.read_text(encoding="utf-8")
        for dead in ("mcp_connect_agency", "mcp_connect_fun", "mcp_connect_weather",
                     "mcp_connect_calculator", "mcp_connect_file_ops",
                     "mcp_connect_text_processing"):
            assert dead not in src, f"{dead} 方法已删, 不应复活"


class TestRegisterGoesThroughPlugins:
    """/mcp register 生成插件目录 (MCP 单源), 不再写 json 第二来源。"""

    def test_register_writes_plugin_dir_not_json(self):
        src = _MCP_HANDLER.read_text(encoding="utf-8")
        # register handler 必须落插件目录 (data_path("plugins"))
        assert "register_mcp_server" in src, (
            "/mcp register 应生成带 ctx.register_mcp_server 的插件 __init__.py"
        )
        # 不得再走 awesome_mcp_manager.register_server (json 路径)
        assert "awesome_mcp_manager.register_server(" not in src, (
            "/mcp register 不得再写 mcp_custom_servers.json 第二来源"
        )

    def test_legacy_register_server_still_exists_for_compat(self):
        """awesome_mcp_manager.unregister_server 保留 (兼容存量 json 注销)。"""
        m = (_REPO_ROOT / "core" / "mcp" / "awesome_mcp_manager.py").read_text(encoding="utf-8")
        assert "def unregister_server" in m, (
            "unregister 兼容旧 json 存量, 方法需保留"
        )


class TestDeadFileRemoved:
    """cli/mcp_handler.py (旧 MCPHandler, 零 import) 不得复活。"""

    def test_legacy_mcp_handler_file_gone(self):
        legacy = _REPO_ROOT / "cli" / "mcp_handler.py"
        assert not legacy.exists(), (
            "旧 MCPHandler 死文件 cli/mcp_handler.py 已于 2026-10-22 删除, 不应复活"
        )
