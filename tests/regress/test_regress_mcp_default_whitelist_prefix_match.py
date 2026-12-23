"""回归守卫: MCP 白名单按**前缀**匹配服务器名 (2026-11-21 现场修复).

背景: 2026-11-14 加的按服务器名白名单 (``XIAOLEI_ALLOWED_MCP_SERVERS``, 默认
"github,remotion") 是**精确匹配**; 而插件注册名带后缀 — github_mcp 插件注册
``github-mcp``、remotion 插件注册 ``remotion-mcp`` → 默认白名单一个都命不中 →
实际效果 = 默认把**全部** MCP 真工具过滤掉, LLM 工具表 0 个 MCP 工具
(2026-11-21 实测 ``_mcp_registry`` 六台全 0, 26 个 github-mcp 工具全被丢)。

现场 (会话 2026-11-21_085907): 任务「在 GitHub 上看 Univer, 用 github-mcp
工具」, agent 工具表里没有 github-mcp → fetch_url 直连 api.github.com
被拒两次 → 只能给用户列 web_search 兜底方案。用户体感: 「不太喜欢用
MCP 工具」— 不是偏好, 是工具根本不在表里 (隔离)。

为什么之前没被发现: 测试口径 ``XIAOLEI_TEST_MODE=1`` 让 ``allowed_servers=None``
(全放行), 白名单过滤只走生产口径, 旧守卫 (test_regress_mcp_hot_expand_table)
全部藏在测试口径里没踩到。本守卫**显式关掉 TEST_MODE** 走生产过滤路径。

修法: 白名单条目改为前缀匹配 (``github`` 命中 ``github-mcp``), 默认值不变;
精确名是前缀的特例 (服务器字面叫 ``github`` 仍放行)。空 env = 不过滤
(与 None 语义一致; 旧代码空 env 会过滤全部 — 一并修正)。
"""
import os
import asyncio
from typing import Optional

from tests.regress.test_regress_mcp_hot_expand_table import (
    _FakeMcpClient,
    _fake_connect_all,
)

# fake server → 工具名 (避开内置/影子工具名)
_FAKE_TOOL_MAP = {
    "github-mcp": [
        {"name": "repo_search", "description": "d", "inputSchema": {"type": "object"}},
        {"name": "list_releases", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "remotion-mcp": [
        {"name": "render_movie", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "github": [
        {"name": "legacy_gh_query", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "meituan-travel": [
        {"name": "travel_query", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "filesystem": [
        {"name": "fs_probe", "description": "d", "inputSchema": {"type": "object"}},
    ],
    "notgithub-x": [
        {"name": "x_query", "description": "d", "inputSchema": {"type": "object"}},
    ],
}


def _fresh_registry(monkeypatch):
    """复用热展开守卫的 fresh registry + fake mcp_client 基建, 换上本守卫的 server 集合."""
    import core.multi_agent_v2.tools.tool_registry as tr
    tr._registry = None
    reg = tr.get_tool_registry()

    class _FakeClient(_FakeMcpClient):
        _tools_map = _FAKE_TOOL_MAP

        async def list_servers(self):
            return set(self._tools_map.keys())

    import core.mcp.mcp_client as mcp_client_mod
    fake = _FakeClient()
    monkeypatch.setattr(mcp_client_mod, "mcp_client", fake, raising=False)
    import sys
    if "core.mcp.mcp_client" in sys.modules:
        sys.modules["core.mcp.mcp_client"].mcp_client = fake

    import core.mcp.plugin_bridge as pb
    monkeypatch.setattr(pb, "connect_all_plugin_mcp_servers", _fake_connect_all())
    return reg


def _run_expand(monkeypatch, allowed_env: Optional[str], test_mode: bool = False) -> dict:
    """关掉 TEST_MODE 走生产白名单路径, 跑一次热展开, 返回 _mcp_registry 计数."""
    if test_mode:
        monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")
    else:
        monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)
    if allowed_env is None:
        monkeypatch.delenv("XIAOLEI_ALLOWED_MCP_SERVERS", raising=False)
    else:
        monkeypatch.setenv("XIAOLEI_ALLOWED_MCP_SERVERS", allowed_env)

    reg = _fresh_registry(monkeypatch)
    asyncio.run(reg._expand_plugin_mcp_tools())
    return reg._mcp_registry


def test_default_whitelist_hits_prefixed_server_names(monkeypatch):
    """核心回归: 默认值 "github,remotion" 必须命中真实注册名 github-mcp / remotion-mcp.

    旧精确匹配下这两个都是 0 (全被过滤) → LLM 表 0 个 MCP 真工具。
    """
    reg_counts = _run_expand(monkeypatch, allowed_env=None)
    assert reg_counts.get("github-mcp") == 2, (
        f"默认白名单 github 必须前缀命中 github-mcp: {reg_counts}")
    assert reg_counts.get("remotion-mcp") == 1, (
        f"默认白名单 remotion 必须前缀命中 remotion-mcp: {reg_counts}")
    # 不在白名单的照旧过滤 (白名单的降噪目的保留)
    assert reg_counts.get("meituan-travel", 0) == 0, reg_counts
    assert reg_counts.get("filesystem", 0) == 0, reg_counts


def test_prefix_is_not_substring(monkeypatch):
    """前缀不是子串: notgithub-x 含 'github' 但不在开头 → 必须仍被过滤."""
    reg_counts = _run_expand(monkeypatch, allowed_env=None)
    assert reg_counts.get("notgithub-x", 0) == 0, (
        f"前缀匹配不许退化成子串匹配: {reg_counts}")


def test_literal_exact_name_still_passes(monkeypatch):
    """整名匹配是前缀的特例: 服务器字面叫 github (旧名) 也放行."""
    reg_counts = _run_expand(monkeypatch, allowed_env=None)
    assert reg_counts.get("github") == 1, f"github 整名应命中前缀 github: {reg_counts}"


def test_explicit_env_entries_also_prefix_match(monkeypatch):
    """显式 env 值同样按前缀 — 'meituan' 命中 meituan-travel, github-mcp 让位."""
    reg_counts = _run_expand(monkeypatch, allowed_env="meituan,filesystem")
    assert reg_counts.get("meituan-travel") == 1, reg_counts
    assert reg_counts.get("filesystem") == 1, reg_counts
    assert reg_counts.get("github-mcp", 0) == 0, reg_counts


def test_test_mode_still_unrestricted(monkeypatch):
    """旧语义不动: XIAOLEI_TEST_MODE=1 → 全放行 (fake mcp_client 口径)."""
    reg_counts = _run_expand(monkeypatch, allowed_env=None, test_mode=True)
    assert reg_counts.get("meituan-travel") == 1, reg_counts
    assert reg_counts.get("notgithub-x") == 1, reg_counts


def test_empty_env_means_no_filter(monkeypatch):
    """空 env = 不过滤 (与 None 语义一致). 旧代码空 env 会过滤全部 — 一并修正."""
    reg_counts = _run_expand(monkeypatch, allowed_env="")
    assert reg_counts.get("meituan-travel") == 1, (
        f"空 env 应视为无白名单限制: {reg_counts}")
