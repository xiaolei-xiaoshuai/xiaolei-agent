"""回归守卫: 新插件系统 (PluginManager) 的 mcp / tool 注册面可用验证.

历史:
  2026-10-02 旧插件系统退役方案 Step 1/3 曾以旧/新双路专家计数 + 样例命中
  做等价性快照, 依赖 get_skill_registry / SkillDispatcher /
  core/skills/agency_agents_register 等 System B 组件.

  2026-10-11 System B 已整体删除 (get_skill_registry / SkillDispatcher /
  agency_agents_register 均不再存在), 原 4 个 System B 路径的专家/技能
  断言已随组件删除:
    - test_expert_count_at_least_200
    - test_code_review_experts_in_registry
    - test_match_expert_skill_keyword_routing
    - test_new_plugin_expert_count_at_least_200
  本文件迁移为纯新插件系统 (PluginManager) 等价断言: 只保留插件 mcp / tool
  注册验证, 不再引用任何已删模块.

  2026-10-20 测试 MCP 清理 (用户定调): plugins/test_mcp_servers 已删 —
  18 台"测试/工具类"MCP 是历史遗留, 无实际用途。test_new_plugin_mcp_servers_registered
  迁移为只守"真实 MCP 插件"(remotion-mcp 等) 的注册, 不再断言 test_mcp_servers。
  守卫对象从"test_mcp_servers 存在"变为"remotion-mcp 存在 + 无 test_mcp_servers 残留"。

  2026-11-10 第三次迁移 (仓库 plugins/ 退役, 用户拍板 `~/.xiaolei/plugins` 是唯一来源):
  原断言读**仓库内** plugins/remotion 这个具体插件 —— 插件目录退役后该对象不存在,
  守卫退化为空转。现改为**封闭宇宙夹具**: 临时目录里造等价插件 (register_tool /
  register_mcp_server 各一), 断言 PluginManager 的 tool / mcp 两面确实通得上。
  守的是"机制可用"(原意), 不再守"某个具体插件随仓库分发"(已废弃的布局)。
"""
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def isolated_plugins(tmp_path, monkeypatch):
    """bundled / user 目录都指向 tmp —— 仓库 plugins/ 已退役, 不依赖磁盘布局。"""
    import core.plugin_registry as pr
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    bundled.mkdir(parents=True, exist_ok=True)
    user.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", bundled)
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", user)
    pr.reset_plugin_manager()
    yield user
    pr.reset_plugin_manager()


def _mk_tool_plugin(base: Path, dir_name: str, tool_name: str) -> None:
    d = base / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f'name: {dir_name}\nversion: "1.0"\n'
        f'description: equivalence probe\npip_dependencies: []\nhooks: []\n',
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(f'''
def _handler(args):
    return {{"ok": True, "echo": args}}


def register(ctx):
    ctx.register_tool(
        name="{tool_name}",
        handler=_handler,
        schema={{"description": "probe tool", "parameters": {{"type": "object", "properties": {{}}}}}},
        toolset="misc",
    )
''', encoding="utf-8")


def _mk_mcp_plugin(base: Path, dir_name: str, mcp_name: str) -> None:
    d = base / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f'name: {dir_name}\nversion: "1.0"\n'
        f'description: mcp equivalence probe\npip_dependencies: []\nhooks: []\n',
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(f'''
def register(ctx):
    ctx.register_mcp_server(
        name="{mcp_name}",
        command="echo probe",
        transport="stdio",
    )
''', encoding="utf-8")


def test_plugin_tool_face_registered(isolated_plugins):
    """插件 register_tool → PluginManager.get_tools() 可见 (tool 面通得上)"""
    os.environ.setdefault("XIAOLEI_REPO_ROOT", str(REPO_ROOT))
    from core.plugin_registry import get_plugin_manager
    _mk_tool_plugin(isolated_plugins, "tool_probe", "video_generation")
    pm = get_plugin_manager()
    pm.discover(force=True)
    pm.activate_all()
    tools = pm.get_tools()
    assert "video_generation" in tools, (
        f"插件 tool 面未注册进 PluginManager, 现有: {list(tools.keys())}"
    )


def test_plugin_mcp_face_registered(isolated_plugins):
    """插件 register_mcp_server → get_mcp_servers() 可见 (mcp 面通得上);
    且历史遗留的 test_mcp_servers 残留不得复活。"""
    os.environ.setdefault("XIAOLEI_REPO_ROOT", str(REPO_ROOT))
    from core.plugin_registry import get_plugin_manager
    _mk_mcp_plugin(isolated_plugins, "mcp_probe", "remotion-mcp")
    pm = get_plugin_manager()
    pm.discover(force=True)
    pm.activate_all()
    mcp_servers = pm.get_mcp_servers()
    assert "remotion-mcp" in mcp_servers, (
        f"插件 mcp 面未注册进 PluginManager, 现有 MCP: {list(mcp_servers.keys())}"
    )
    # 测试残留 test_mcp_servers 的 MCP 名 (calculator-mcp 等 18 台) 不应存在
    _test_mcp_markers = ("calculator-mcp", "weather-mcp", "fun-mcp",
                         "file-ops-mcp", "text-processing-mcp", "game-mcp")
    residual = [n for n in mcp_servers.keys() if n in _test_mcp_markers]
    assert not residual, (
        f"测试 MCP 残留未清干净: {residual} — 2026-10-20 已删 test_mcp_servers"
    )
