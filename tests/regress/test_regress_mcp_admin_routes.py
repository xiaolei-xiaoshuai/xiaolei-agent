# tests/regress/test_regress_mcp_admin_routes.py
"""回归守卫（2026-12-06 P0）：网页端 MCP 服务器管理 CRUD。

旧实现：McpView 只读 42 行，不能加/删/启停；config/mcp_servers.yml 仅展示。
新路由：用户态 ~/.xiaolei/mcp_web_servers.json 的 CRUD + 参数校验。
"""
import json

import pytest

from api.routes import mcp_admin


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_admin, "_config_file", lambda: str(tmp_path / "mcp_web_servers.json"))
    return tmp_path


def test_add_list_patch_remove(isolated):
    added = mcp_admin.add_server(mcp_admin.McpServerReq(
        name="web-calc", transport="stdio", command="python3 mcp/calculator_mcp_server.py",
        description="测试计算器",
    ))
    assert added["name"] == "web-calc" and added["enabled"] is True
    assert mcp_admin.list_servers()["total"] == 1

    patched = mcp_admin.patch_server("web-calc", mcp_admin.McpPatchReq(enabled=False, description="改了"))
    assert patched["enabled"] is False and patched["description"] == "改了"

    mcp_admin.remove_server("web-calc")
    assert mcp_admin.list_servers()["total"] == 0


def test_http_server_allowed_and_validated(isolated):
    added = mcp_admin.add_server(mcp_admin.McpServerReq(
        name="remote", transport="http", url="http://127.0.0.1:9999/mcp",
    ))
    assert added["transport"] == "http"
    with pytest.raises(Exception):
        mcp_admin.add_server(mcp_admin.McpServerReq(
            name="bad", transport="http", url="ftp://bad",
        ))
    with pytest.raises(Exception):
        mcp_admin.add_server(mcp_admin.McpServerReq(
            name="bad2", transport="stdio", command="",
        ))


def test_display_merge_in_extensions(isolated, monkeypatch):
    """用户态配置并入 /api/extensions/mcp 展示（source=web / web-disabled）。"""
    mcp_admin.add_server(mcp_admin.McpServerReq(
        name="web-only", command="python3 x.py",
    ))
    import extensions

    # env 覆盖用户态 MCP 配置文件路径（extensions.list_mcp 读它）
    monkeypatch.setenv("XIAOLEI_MCP_WEB_FILE", str(isolated / "mcp_web_servers.json"))
    rows = extensions.list_mcp().get("servers", [])
    assert any(r.get("name") == "web-only" for r in rows), "用户态 MCP 必须并入展示"
