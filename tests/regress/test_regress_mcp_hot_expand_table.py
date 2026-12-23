"""回归守卫: MCP 热展开 + 表格注册 (方案A, 2026-10-20).

背景: 此前 discover_all 只给 MCP 挂"占位牌"(xxx__stub, 不连不展开),
get_tools_for_task 又把 stub 过滤掉 → LLM 工具表里 0 个 MCP 真工具,
LLM 只能绕 execute_shell 调 MCP, 无法"识别 MCP 工具并直接调用"。

方案A 修复: discover_all 里 _expand_plugin_mcp_tools() 把已激活插件的 MCP
真工具热展开填进 _tools + _mcp_registry; get_tools_for_task 把已展开的
MCP 真工具排进 max_tools 名额(与内置工具平等)。

守卫断言 (用 fake mcp_client 模块 + fake 插件桥接, 避免真连 npx):
  1. discover_all 后, 能拉到工具的 server → _mcp_registry 记录 + 真工具进 _tools
  2. get_tools_for_task 返回的表里含该 server 的真工具 (不再是 stub)
  3. 拉不到工具的 server → 保持 stub 占位, 不进 registry (省 token 不丢)
"""
import os
import asyncio
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeMcpClient:
    """fake mcp_client: filesystem 拉 2 工具, dead-server 拉 0 (验证占位保持)."""

    _tools_map = {
        "filesystem": [
            # 迁移说明 (2026-10-20 二轮): 原本样本是 write_file / read_text_file。
            # 现在两者都不进表了 —— write_file 与内置同名 (内置优先, 见
            # _mcp_shadows_builtin), read_text_file 属影子工具 (见
            # MCP_SHADOWED_BY_BUILTIN)。改用两个无内置同义实现的名字验证
            # "热展开真工具照常进表" 这个方案A 语义本身。
            # 迁移说明 (2026-10-22): read_media_file 已归入影子工具
            # (→ 内置 read_file), 改用 get_file_info 这个仍无内置同义的名字。
            {"name": "directory_tree", "description": "tree", "inputSchema": {"type": "object"}},
            {"name": "get_file_info", "description": "stat", "inputSchema": {"type": "object"}},
        ],
        # 同名冲撞组: 验证内置优先 (MCP 的 read_file/search_files 不许覆盖内置),
        # 以及 read_text_file 这类"换了名字的同义工具"由影子抑制处理。
        "shadow-server": [
            {"name": "read_file", "description": "mcp read", "inputSchema": {"type": "object"}},
            {"name": "search_files", "description": "mcp search", "inputSchema": {"type": "object"}},
            {"name": "read_text_file", "description": "mcp read text", "inputSchema": {"type": "object"}},
            {"name": "read_multiple_files", "description": "mcp read many", "inputSchema": {"type": "object"}},
        ],
        "dead-server": [],
    }

    async def list_servers(self):
        return set(self._tools_map.keys())

    async def connect_server(self, name, command, args, cwd=None,
                             http_url=None, env=None):
        return True

    async def list_tools(self, name):
        return list(self._tools_map.get(name, []))


def _fake_connect_all():
    async def _c(pm=None):
        return [], []
    return _c


def _fresh_registry(monkeypatch):
    """重置 ToolRegistry 单例 + fake mcp_client 模块 + fake 插件桥接."""
    os.environ.setdefault("XIAOLEI_REPO_ROOT", str(REPO_ROOT))
    import core.multi_agent_v2.tools.tool_registry as tr
    tr._registry = None
    reg = tr.get_tool_registry()

    # mcp_client 在 _discover_mcp_configs / _expand_plugin_mcp_tools 里是
    # "from core.mcp.mcp_client import mcp_client" (延迟 import, 取模块属性),
    # 用 unittest.mock.patch 显式 patch 模块属性, 保证每次 import 都拿到 fake
    import core.mcp.mcp_client as mcp_client_mod
    fake = _FakeMcpClient()
    monkeypatch.setattr(mcp_client_mod, "mcp_client", fake, raising=False)
    # 双保险: patch 到 sys.modules 已缓存的模块 (conftest 可能 import 过)
    import sys
    if "core.mcp.mcp_client" in sys.modules:
        sys.modules["core.mcp.mcp_client"].mcp_client = fake

    # 防 discover_all 里的插件桥接真连 137 台 npx — fake 掉
    import core.mcp.plugin_bridge as pb
    monkeypatch.setattr(pb, "connect_all_plugin_mcp_servers", _fake_connect_all())
    return reg


def test_mcp_hot_expand_registers_real_tools(monkeypatch):
    """能拉到工具的 MCP server → 真工具进 _tools + _mcp_registry (非 stub)."""
    reg = _fresh_registry(monkeypatch)
    asyncio.run(reg.discover_all())

    # 1) _mcp_registry 记录了 filesystem (2 工具)
    assert "filesystem" in reg._mcp_registry, (
        f"filesystem 未进 _mcp_registry: {reg._mcp_registry}"
    )
    assert reg._mcp_registry["filesystem"] == 2

    # 2) 真工具在 _tools (非 stub), stub 被替换
    fs_names = {t.name for t in reg._tools.values() if t.server == "filesystem"}
    assert "directory_tree" in fs_names and "get_file_info" in fs_names, (
        f"filesystem 真工具未展开: {fs_names}"
    )
    assert "filesystem__stub" not in reg._tools, "filesystem stub 应被真工具替换"

    # 3) 拉不到工具的 dead-server 保持 stub 占位, 不进 registry
    assert "dead-server__stub" in reg._tools, "拉不到工具的 server 应保持 stub"
    assert "dead-server" not in reg._mcp_registry, "拉不到工具的 server 不进 registry"


def test_mcp_tools_enter_llm_table_not_stub(monkeypatch):
    """方案A 核心: get_tools_for_task 返回的 LLM 表里, 已展开 MCP 真工具能进名额.

    旧行为: MCP 只有 stub, get_tools_for_task 过滤 stub → 表里 0 个 MCP。
    新行为: 真工具排进表, 与内置工具平等进 max_tools 名额。
    """
    reg = _fresh_registry(monkeypatch)

    async def run():
        await reg.discover_all()
        return await reg.get_tools_for_task("test", max_tools=50)

    table = asyncio.run(run())
    # 样本 = directory_tree + get_file_info (都无内置同义实现, 必须照常进表)
    mcp_in_table = [t for t in table if t.server == "filesystem"]
    assert len(mcp_in_table) == 2, (
        f"filesystem 真工具未进 LLM 表 (方案A 核心): "
        f"表里共 {len(table)} 个, filesystem MCP 的 {len(mcp_in_table)}"
    )
    assert not any(t.name == "read_text_file" for t in table), (
        "MCP 影子工具 (read_text_file) 不该进表 — 内置 read_file 已覆盖")
    # 无 stub 进表
    assert all("stub" not in (t.tags or []) for t in table), "stub 不应进 LLM 表"


def test_builtin_tools_win_over_same_name_mcp(monkeypatch):
    """内置优先: MCP server 提供同名工具时, 不许覆盖内置实现.

    这是 2026-10-20 deerflow 复测挖出来的**总根因**:
    MCP filesystem 的工具名 (read_file / write_file / edit_file / search_files)
    与内置完全同名, 热展开时 `self._tools[fn] = ...` 无条件覆盖 →
    内置 read_file 的目录守卫 / `[已读]` 去重 / 循环检测, 以及 search_files
    的有界遍历全部失效。现场表现:
      - `read_text_file({'path': '<目录>'})` 把目录当文件读, 没人拦;
      - 49 次 list_directory 里 32 次完全同一条, 没人拦;
      - `search_files({path:'/Users', ...})` 同步扫盘 6 分钟, 整机冻住。
    内置 tool 的 server 必须是 __builtin__, 且同名 MCP 工具不得进表。
    """
    from core.multi_agent_v2.tools.tool_registry import SERVER_BUILTIN

    reg = _fresh_registry(monkeypatch)
    asyncio.run(reg.discover_all())

    # 1) 内置实现没被换掉
    for name in ("read_file", "write_file", "edit_file", "search_files"):
        td = reg._tools.get(name)
        assert td is not None, f"内置 {name} 丢了"
        assert td.server == SERVER_BUILTIN, (
            f"内置 {name} 被 MCP 覆盖了 (server={td.server})")

    # 2) 同名 MCP 工具被丢弃
    # 迁移说明 (2026-10-22): 样本里原来的 get_file_info 挪到 filesystem 组
    # (给 read_media_file 让位), shadow-server 现在全是同名/同义工具 → 保留 0 个。
    shadow_server_tools = {t.name for t in reg._tools.values()
                           if t.server == "shadow-server"}
    assert shadow_server_tools == set(), (
        f"shadow-server 的工具全被内置换掉, 不应残留: {shadow_server_tools}")
    assert reg._mcp_registry["shadow-server"] == 0, "计数只算真正进表的工具"

    # 3) LLM 表里也看不到 MCP 版 read_file/search_files/read_text_file
    table = asyncio.run(reg.get_tools_for_task("test", max_tools=200))
    names = {t.name for t in table}
    assert "read_file" in names and "search_files" in names
    assert not any(t.name == "read_file" and t.server == "shadow-server" for t in table)
    assert "read_text_file" not in names, "同名不同字的影子工具也要抑制"
    assert "get_file_info" in names
