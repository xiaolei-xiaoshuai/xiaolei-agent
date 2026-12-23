"""回归守卫: MCP connect_server 同名去重 — 先断后连, 新配置必生效.

根因 (2026-10-02 旧插件系统退役方案 Step 0):
  旧系统 plugin/github_mcp 与新系统 plugins/github_mcp 两条路都调
  mcp_client.connect_server("github-mcp", ...), 后连者静默覆盖前者, 无守卫。
  双 github-mcp 并存时"谁最后连上谁说了算"——配置漂移不可审计。

修复: core/mcp/mcp_client.py MCPClientManager.connect_server 加同名去重:
  已配置的 server 名再连 → 先 _cleanup_connection(断 stdio 子进程 + http 连接)
  → 覆盖新配置, 打 WARNING (可审计)。保证"新配置生效"而非半新半旧。

守卫目标 (tests/regress/test_regress_mcp_same_name_dedup.py):
  1. 同名重复 connect: 旧配置被新配置完全替换 (command/args/env 全换新),
     且 _server_configs 里只剩一份。
  2. 重复 connect 触发 WARNING 日志 (去重事件可审计)。
  3. 已活的 stdio 连接 (process) 在重复 connect 时被 terminate 清理,
     不残留旧进程 (先断后连, 非"跳过")。
"""
import logging
from typing import List

import pytest


@pytest.fixture()
def fresh_mcp_manager():
    """每个测试给一个独立 MCPClientManager, 不碰全局 mcp_client 单例"""
    from core.mcp.mcp_client import MCPClientManager
    return MCPClientManager()


def test_same_name_reconnect_replaces_config(fresh_mcp_manager, monkeypatch):
    """同名再连: 新配置完全生效 (command/args/env 全换新), 配置池只剩一份"""
    mgr = fresh_mcp_manager
    assert mgr.connect_server is not None or True  # noqa: B011
    import asyncio

    async def _run():
        await mgr.connect_server(
            name="probe-dedup",
            command="python3",
            args=["old_script.py"],
            env={"OLD": "1"},
        )
        await mgr.connect_server(
            name="probe-dedup",
            command="npx",
            args=["-y", "new-pkg"],
            env={"NEW": "2"},
        )
        cfgs = await mgr.list_servers()
        return cfgs, mgr._server_configs

    cfgs, server_configs = asyncio.run(_run())
    assert cfgs == ["probe-dedup"]          # 仍只有一个同名条目
    cfg = server_configs["probe-dedup"]
    assert cfg["command"] == "npx"          # 新命令生效 (旧配置被覆盖, 非追加)
    assert cfg["args"] == ["-y", "new-pkg"]
    assert cfg["env"] == {"NEW": "2"}


def test_same_name_reconnect_warns(fresh_mcp_manager, caplog):
    """同名再连必须打 WARNING — 去重事件可审计"""
    import asyncio

    async def _run():
        await fresh_mcp_manager.connect_server(
            name="probe-dedup", command="python3", args=["a.py"])
        await fresh_mcp_manager.connect_server(
            name="probe-dedup", command="python3", args=["b.py"])

    with caplog.at_level(logging.WARNING, logger="core.mcp.mcp_client"):
        asyncio.run(_run())
    warnings = [r.message for r in caplog.records
                if r.levelno >= logging.WARNING and "probe-dedup" in r.message]
    assert warnings, f"同名重复 connect 应打 WARNING, got: {[r.message for r in caplog.records]}"


def test_reconnect_cleans_stale_stdio_connection(fresh_mcp_manager, monkeypatch):
    """先断后连: 旧的活 stdio 子进程在重复 connect 时被清理, 不残留"""
    import asyncio
    from core.mcp import mcp_client as mcp_mod

    mgr = fresh_mcp_manager

    class _FakeProcess:
        def __init__(self):
            self.returncode = None          # 模拟"仍在运行"
            self.terminated = False

        def terminate(self):
            self.terminated = True

        async def wait(self):
            self.returncode = -15

    fake_proc = _FakeProcess()
    from core.mcp.mcp_client import _Connection

    # 预置一个已活的 stdio 连接, 模拟"先连接过"
    mgr._connections["probe-dedup"] = _Connection(
        process=fake_proc, server_name="probe-dedup", initialized=True)

    async def _run():
        await mgr.connect_server(
            name="probe-dedup", command="python3", args=["x.py"])

    asyncio.run(_run())
    # 旧进程被 terminate, 连接池已移除
    assert fake_proc.terminated, "先断后连应 terminate 旧子进程"
    assert "probe-dedup" not in mgr._connections, "重复 connect 应清掉旧连接"
    # 新配置已写入
    assert "probe-dedup" in mgr._server_configs
