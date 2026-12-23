"""回归守卫: MCP 在册表 vs 热展开对账 + 差异注入 LLM (方案A 后半段, 2026-10-20).

用户定调: 用户加载 MCP 插件后热加载, 若热加载结果与"在册表"(已连进 mcp_client 的
server)有差异 (某 server 在册但没展开出工具), 不让系统静默吞掉 — 把差异清单交给
LLM, 由 LLM 在任务里自行解决 (重试/换工具/提示用户配密钥)。

守卫:
  1. 在册但拉不到工具的 server → 进 _mcp_table_mismatches
  2. 在册且展开了的 server → 不在差异清单
  3. render_mcp_mismatch_block 生成 <mcp_mismatches> 块 (空时返回空串)

隐患2 修 (2026-10-20): 对账源必须是"在册表"(mcp_client.list_servers), 不是"插件声明表"
(pm.get_mcp_servers) — 否则"声明了但没连进 mcp_client 的 93 台 npx"(密钥没配那批)
全被判成差异, 吓唬 LLM。
"""
import os
import asyncio
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeMcpClient:
    """在册表 = {filesystem, dead-server}. filesystem 拉得到 (2 工具), dead-server 拉不到."""

    _tools_map = {
        "filesystem": [
            {"name": "write_file", "description": "w", "inputSchema": {"type": "object"}},
            {"name": "read_text_file", "description": "r", "inputSchema": {"type": "object"}},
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


def _fresh(monkeypatch):
    os.environ.setdefault("XIAOLEI_REPO_ROOT", str(REPO_ROOT))
    import core.multi_agent_v2.tools.tool_registry as tr
    tr._registry = None
    reg = tr.get_tool_registry()

    import core.mcp.mcp_client as mcp_client_mod
    fake = _FakeMcpClient()
    monkeypatch.setattr(mcp_client_mod, "mcp_client", fake, raising=False)
    import sys
    if "core.mcp.mcp_client" in sys.modules:
        sys.modules["core.mcp.mcp_client"].mcp_client = fake

    import core.mcp.plugin_bridge as pb
    monkeypatch.setattr(pb, "connect_all_plugin_mcp_servers", _fake_connect_all())
    return reg


def test_mismatch_detected_for_unexpanded(monkeypatch):
    """在册但拉不到工具的 server → 进差异清单; 在册且展开了的 → 不在清单.

    隐患2: 对账用"在册表", 不在册但插件声明了的 (如密钥没配的 npx) 不算差异。
    """
    reg = _fresh(monkeypatch)

    async def run():
        await reg.discover_all()
        return reg

    reg = asyncio.run(run())

    # dead-server 在册但拉不到 → 在差异清单
    mm = reg.get_mcp_table_mismatches()
    assert any(m["server"] == "dead-server" for m in mm), (
        f"dead-server (在册但拉不到工具) 应进差异清单: {mm}"
    )
    # filesystem 在册且展开成功 → 不在差异清单
    assert not any(m["server"] == "filesystem" for m in mm), (
        f"filesystem 已展开, 不应在差异清单: {mm}"
    )
    # 不在册的 server 绝不算差异 (隐患2 核心)
    assert not any(m["server"] not in ("dead-server",) for m in mm), (
        f"不在册表里的 server 不应被算差异: {mm}"
    )


def test_mismatch_block_render(monkeypatch):
    """有差异时渲染 <mcp_mismatches> 块; 无差异时返回空串."""
    reg = _fresh(monkeypatch)

    async def run():
        await reg.discover_all()
        return reg

    reg = asyncio.run(run())
    block = reg.render_mcp_mismatch_block()
    assert "<mcp_mismatches" in block and "dead-server" in block, (
        f"差异块应含 dead-server: {block[:200]}"
    )

    # 无差异时返回空串
    reg._mcp_table_mismatches = []
    assert reg.render_mcp_mismatch_block() == ""
