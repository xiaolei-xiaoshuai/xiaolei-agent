"""守卫: MCP 启动状态不刷终端 + /mcp list 一次看全 (2026-10-21)。

## 用户要求

> 一开头的时候不要把什么MCP连接、什么MCP没连接显示出来。直接在用户输入杠MCP的
> 时候，可以直接看哪些连接，哪些没连接，哪些要关，哪些不关。

## 做法

- `cli/logging_system._McpBootNoiseFilter` 挂在**控制台** handler 上, 只过滤
  `MCP 服务器 '…'` / `MCP 工具 …` 两类启动状态行; 文件日志照旧,
  同名去重守卫 (`test_regress_mcp_same_name_dedup`) 断言的 WARNING 也不受影响。
- `/mcp list` (`cli/handlers/mcp_handler.py`, **不是**早已无人 import 的
  `cli/mcp_handler.py`) 三段展示: ✅已连接 / ⏸已配置未连接 / 📦可快速连接。
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli.logging_system import _McpBootNoiseFilter


def _rec(msg: str, level: int = logging.WARNING) -> logging.LogRecord:
    return logging.LogRecord("t", level, __file__, 1, msg, None, None)


class TestBootNoiseFilter:
    def test_filters_mcp_status_lines(self):
        f = _McpBootNoiseFilter()
        assert not f.filter(_rec(
            "MCP 服务器 'filesystem' 已配置/连接, 先断后连以保证新配置生效"))
        assert not f.filter(_rec(
            "MCP 工具 read_file (来自 filesystem) 丢弃: 与内置工具 read_file 同名"))

    def test_keeps_real_warnings(self):
        """真实的运行告警一条都不能吞 (429 是用户最该看到的)。"""
        f = _McpBootNoiseFilter()
        assert f.filter(_rec("Agnes 429 限流 (连击=1) → 冷却 141s 让其他调用方让路, 先试切备用模型"))
        assert f.filter(_rec("LLM API 不可用，连续失败=0 backend=Agnes"))
        assert f.filter(_rec("MCP 在册表 vs 热展开差异 1 台: ['remotion-mcp']"))

    def test_console_handler_actually_wears_filter(self):
        """光有 filter 类不够 —— 必须真的挂在控制台 handler 上。"""
        from cli.logging_system import init_logger

        init_logger(log_file="", log_to_console=True)
        f = _McpBootNoiseFilter()
        root = logging.getLogger()
        assert any(any(isinstance(x, _McpBootNoiseFilter) for x in h.filters)
                   for h in root.handlers), \
            f"控制台 handler 没挂过滤器: {[(h, h.filters) for h in root.handlers]}"


@pytest.mark.asyncio
async def test_mcp_list_shows_three_sections(capsys):
    """/mcp list 必须同时给出 已连接 / 已配置未连接 / 可快速连接。"""
    from cli.handlers.mcp_handler import McpHandler

    handler = McpHandler(MagicMock())
    fake_mgr = MagicMock()
    fake_mgr.get_connected_servers.return_value = ["connected-one"]
    fake_mgr.get_available_quick_connect.return_value = ["idle-two", "free-three"]

    fake_client = MagicMock()
    fake_client.list_servers = AsyncMock(return_value=["connected-one", "idle-two"])

    with patch("core.mcp.awesome_mcp_manager.awesome_mcp_manager", fake_mgr), \
            patch("core.mcp.mcp_client.mcp_client", fake_client):
        await handler.mcp_list_servers(None)

    out = capsys.readouterr().out
    assert "已连接 (1)" in out and "connected-one" in out
    assert "已配置未连接 (1)" in out and "idle-two" in out, \
        f"没告诉用户哪些没连: {out}"
    assert "可快速连接 (1)" in out and "free-three" in out
    assert "connected-one" not in out.split("可快速连接")[1], \
        "已连接的又出现在可快速连接里"
