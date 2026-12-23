# 回归守卫: 三个 CLI 命令清理/修复 (2026-10-06 会话; 2026-11-20 精简为 2 Pattern)
#
# 1. /branch /fork 已删除 (生成分支快照无下游消费方, 死功能)
# 2. /orchestrate 裸命令时第二层 (2 种 Pattern ①/③) 可见, 不让用户猜
# 3. /orchestrate help 输出包含 ① 和 ③ 两个 Pattern 编号

import io
import contextlib
import re
import unittest.mock as mock

import pytest


# ── 1. /branch /fork 已从 COMMAND_MAP + 枚举 + dispatch 中移除 ─────────────

def test_branch_fork_removed_from_command_map():
    from cli.command_parser import get_command_parser
    p = get_command_parser()
    assert "/branch" not in p.COMMAND_MAP, "/branch 应已删除 (无下游消费方)"
    assert "/fork" not in p.COMMAND_MAP, "/fork 应已删除 (无下游消费方)"


def test_branch_fork_removed_from_enum():
    from cli.command_parser import CommandType
    # 枚举值已不存在
    vals = {c.value for c in CommandType}
    assert "branch" not in vals, "CommandType.BRANCH 应已删除"
    assert "fork" not in vals, "CommandType.FORK 应已删除"


def test_branch_fork_not_in_command_panel():
    from cli.command_panel import CATEGORY_GROUPS
    all_cmds = [c for _, cmds in CATEGORY_GROUPS for c in cmds]
    assert "/branch" not in all_cmds
    assert "/fork" not in all_cmds


# ── 2. /orchestrate 裸命令 → 第二层 2 Pattern 可见 ─────────────────────────

def _run_handler_coro(coro):
    """用全新事件循环跑协程 (隔离全局污染, 不依赖 get_event_loop)。"""
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(coro)
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def test_orchestrate_bare_shows_2_patterns():
    """裸 /orchestrate 输出包含 ① 和 ③ (2 种 Pattern 可见)。"""
    from cli.command_parser import get_command_parser
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)
    p = get_command_parser()

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        _run_handler_coro(h.handle_orchestrate(p.parse("/orchestrate")))
    out = buf.getvalue()
    assert "①" in out, "裸 /orchestrate 输出缺 ①"
    assert "③" in out, "裸 /orchestrate 输出缺 ③"
    # 已删除的 pattern 圈码不应再出现
    for circ in ("②", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"):
        assert circ not in out, f"裸 /orchestrate 输出仍含已删除的 {circ}"
    assert "用法" in out


def test_orchestrate_bare_number_shows_patterns_with_example():
    """/orchestrate 3 (无任务) → 列 2 Pattern + 完整示例 (第二层可见)。"""
    from cli.command_parser import get_command_parser
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)
    p = get_command_parser()

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        _run_handler_coro(h.handle_orchestrate(p.parse("/orchestrate 3")))
    out = buf.getvalue()
    assert "③" in out
    assert "完整示例" in out or "/orchestrate 3" in out


# ── 3. /orchestrate help 输出完整 2 Pattern 说明 ───────────────────────────

def test_orchestrate_help_shows_2_patterns():
    from cli.command_parser import get_command_parser
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)
    p = get_command_parser()

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        _run_handler_coro(h.handle_orchestrate(p.parse("/orchestrate help")))
    out = buf.getvalue()
    assert "2 种 Pattern" in out
    for circ in ("①", "③"):
        assert circ in out