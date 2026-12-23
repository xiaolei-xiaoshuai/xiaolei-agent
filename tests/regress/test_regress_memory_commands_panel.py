"""回归守卫 — 记忆/系统机制命令面板补全 (Step 4)

对齐 AGENTS.md 回归守卫约定: 修一个缺口必须同时提交 1 个最小回归测试。

测试面:
  1. /memory /ledger /continue 在 COMMAND_MAP 注册 (面板数据源 = 同一份, 不漏)
  2. 三者 dispatch 到 session_handler 对应 handler (不走 smart_request 兜底)
  3. 三个 handler 用真实账本数据能跑通 (不抛异常, 写路径走 tmp 不污染生产目录)
"""
import asyncio
import unittest.mock as mock

import pytest

from cli.command_parser import get_command_parser, CommandType


def _make_cli():
    cli = mock.Mock()
    cli.command_parser = get_command_parser()
    cli.chat_history = [{"role": "user", "content": "hi"},
                        {"role": "assistant", "content": "hello"}]
    cli.session_id = "test123"
    cli.user_id = "default_user"
    return cli


# ── 1. COMMAND_MAP 注册 ─────────────────────────────────────────────────────

def test_memory_commands_in_command_map():
    p = get_command_parser()
    assert "/memory" in p.COMMAND_MAP, "面板数据源漏 /memory"
    assert "/ledger" in p.COMMAND_MAP, "面板数据源漏 /ledger"
    assert "/continue" in p.COMMAND_MAP, "面板数据源漏 /continue"
    assert p.COMMAND_MAP["/memory"] == CommandType.MEMORY
    assert p.COMMAND_MAP["/ledger"] == CommandType.LEDGER
    assert p.COMMAND_MAP["/continue"] == CommandType.CONTINUE


# ── 2. dispatch 到 session_handler (不走 smart_request 兜底) ──────────────

def test_memory_commands_dispatch_to_session_handler():
    from cli.enhanced_cli import EnhancedCLI

    cli = mock.Mock(spec=EnhancedCLI)
    cli.command_parser = get_command_parser()
    cli.utility_handler = mock.MagicMock()
    cli.task_handler = mock.MagicMock()
    cli.chat_handler = mock.Mock()
    cli.mcp_handler = mock.MagicMock()
    cli.session_handler = mock.MagicMock()
    cli.chat_history = []
    cli.user_id = "default_user"

    async def run():
        for c in ["/memory", "/ledger", "/continue"]:
            await EnhancedCLI.handle_command(cli, cli.command_parser.parse(c))
        # smart_request 兜底必须没被调 (三者都是本地命令)
        assert not cli.chat_handler.handle_smart_request.called, \
            "记忆类命令误落 smart_request 兜底"

    asyncio.run(run())
    assert cli.session_handler.handle_memory.called, "/memory 未 dispatch"
    assert cli.session_handler.handle_ledger.called, "/ledger 未 dispatch"
    assert cli.session_handler.handle_continue.called, "/continue 未 dispatch"


# ── 3. 三个 handler 用真实账本数据跑通 (写路径走 tmp) ──────────────────────

def test_memory_ledger_continue_handlers_run_cleanly(tmp_path, monkeypatch):
    from cli.handlers.session_handler import SessionHandler

    cli = _make_cli()
    h = SessionHandler(cli)
    p = cli.command_parser

    # /memory (无参): 摘要不抛异常
    h.handle_memory(p.parse("/memory"))
    # /ledger (无参): 最近 10 条不抛异常 (账本空也安全)
    h.handle_ledger(p.parse("/ledger"))
    # /ledger write: 工具写类流水不抛异常
    h.handle_ledger(p.parse("/ledger write"))
    # /continue: 续接提示不抛异常 (无未完成也安全; 2026-10-07 起 handle_continue 为 async)
    asyncio.run(h.handle_continue(p.parse("/continue")))


def test_memory_export_writes_to_tmp(tmp_path, monkeypatch):
    """/memory export 写路径 — monkeypatch 真实函数到 tmp, 不污染生产 ~/Desktop。"""
    import os
    import builtins
    from cli.handlers.session_handler import SessionHandler

    cli = _make_cli()
    h = SessionHandler(cli)

    # 把 _export_memory_md 的写路径重定向到 tmp (直接 patch 函数内部的 expanduser)
    import cli.handlers.session_handler as sh_mod
    real_expand = os.path.expanduser
    monkeypatch.setattr(os.path, "expanduser",
                        lambda p: str(tmp_path / p[2:]) if p.startswith("~/") else real_expand(p))

    p = cli.command_parser.parse("/memory export")
    h.handle_memory(p)
    out = tmp_path / "Desktop" / "小雷会话记忆_test123.md"
    assert out.exists(), "export 未生成记忆 md"
    assert "会话记忆" in out.read_text(encoding="utf-8")
