"""回归守卫: 自动化 MCP server 默认进模型工具表 (2026-12-02 Phase 1).

背景: 默认白名单 XIAOLEI_ALLOWED_MCP_SERVERS="github,remotion" 会把 computer /
agent-browser / ego_lite 三台自动化 server 的工具全挡在工具表外 —— 模型根本
看不到 computer_* / browser_* / ego_* 工具。Phase 1 的解法: 在白名单判断里给
AUTOMATION_MCP_SERVERS 额外默认放行, 不改名 (工具名本就规范)。

同时守卫 connect_automation_mcp_servers(): 生产启动此前只连插件 MCP, .mcp.json
的 computer/agent-browser 走废弃客户端, 模型工具表根本看不到。该函数把它们
接入现行 mcp_client, 且只读自动化清单、跳过 univer 与 disabledMcpServers。

决策约束 (2026-12-01): agent_desktop 不在默认放行清单 —— 网页端去掉、CLI 端
仅手动开启, 不默认进模型工具表。

本守卫显式关掉 XIAOLEI_TEST_MODE 走生产白名单路径 (复用同家族 fake 基建).
"""
import asyncio
import importlib
import json
import sys

from tests.regress.test_regress_mcp_default_whitelist_prefix_match import (
    _fresh_registry,
)

# 自动化 server → 一个不撞内置/影子名的工具 (避开 _mcp_drop_reason)
_AUTOMATION_TOOL_MAP = {
    "computer": [
        {"name": "computer_probe", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "agent-browser": [
        {"name": "browser_probe", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "ego_lite": [
        {"name": "ego_probe", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "agent_desktop": [
        {"name": "desktop_probe", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "github-mcp": [
        {"name": "gh_probe", "description": "d", "inputSchema": {"type": "object"}},
    ],
}


def _run_default(monkeypatch) -> dict:
    import os
    monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)
    monkeypatch.delenv("XIAOLEI_ALLOWED_MCP_SERVERS", raising=False)

    # 用本守卫的 tool map 替换 _fresh_registry 里默认的 map
    import tests.regress.test_regress_mcp_default_whitelist_prefix_match as whitelist_mod
    old_map = whitelist_mod._FAKE_TOOL_MAP
    whitelist_mod._FAKE_TOOL_MAP = _AUTOMATION_TOOL_MAP
    try:
        reg = _fresh_registry(monkeypatch)
        asyncio.run(reg._expand_plugin_mcp_tools())
        return reg._mcp_registry
    finally:
        whitelist_mod._FAKE_TOOL_MAP = old_map


def test_automation_servers_pass_default_whitelist(monkeypatch):
    """computer / agent-browser / ego_lite 默认白名单下必须放行。"""
    counts = _run_default(monkeypatch)
    assert counts.get("computer", 0) == 1, counts
    assert counts.get("agent-browser", 0) == 1, counts
    assert counts.get("ego_lite", 0) == 1, counts


def test_agent_desktop_not_in_default_whitelist(monkeypatch):
    """agent_desktop 按决策不默认放行 (CLI 端仅手动开启)。"""
    counts = _run_default(monkeypatch)
    assert counts.get("agent_desktop", 0) == 0, counts


def test_non_automation_still_filtered(monkeypatch):
    """降噪目的保留: 非自动化、非白名单 server 仍被过滤。"""
    counts = _run_default(monkeypatch)
    # github-mcp 命中默认白名单前缀 github → 放行
    assert counts.get("github-mcp", 0) == 1, counts
    # 其他未列入的不放行 (本 map 里没有, 用 agent_desktop 已覆盖)


def test_connect_automation_reads_only_automation_servers(monkeypatch, tmp_path):
    """connect_automation_mcp_servers 只读 computer/agent-browser, 跳过 univer 与禁用项。"""
    cfg = {
        "mcpServers": {
            "computer": {"command": "python3", "args": ["-c", "pass"]},
            "agent-browser": {"command": "python3", "args": ["-c", "pass"]},
            "univer": {"command": "node", "args": ["x.js"]},
            "disabled-x": {"command": "python3", "args": ["-c", "pass"]},
        },
        "disabledMcpServers": ["disabled-x"],
    }
    cfg_path = tmp_path / ".mcp.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # 用独立 manager 替换模块级实例, 避免污染生产连接池
    mod = sys.modules.get("core.mcp.mcp_client") or importlib.import_module("core.mcp.mcp_client")
    fresh = mod.MCPClientManager()
    monkeypatch.setattr(mod, "mcp_client", fresh, raising=False)

    from core.mcp.plugin_bridge import (
        _AUTOMATION_SERVERS,
        connect_automation_mcp_servers,
    )

    connected, failed = asyncio.run(connect_automation_mcp_servers(str(cfg_path)))
    registered = asyncio.run(fresh.list_servers())
    assert "computer" in connected and "computer" in registered
    assert "agent-browser" in connected
    assert "univer" not in registered, "univer 与自动化无关, 不该接入"
    assert "disabled-x" not in registered, "disabledMcpServers 不该接入"
    assert _AUTOMATION_SERVERS == frozenset({"computer", "agent-browser"})
