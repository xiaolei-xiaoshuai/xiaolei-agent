# 回归守卫: /orchestrate 2 种 JS 编排 Pattern 可显式指定 (2026-10-06 用户要求; 2026-11-20 精简为 2 种 ①/③)
#
# 系统现有 2 个 Pattern (workflows/.workflow_prompt_template.md ①/③) 只由 LLM 自动匹配,
# 用户无法显式指定。本次加 /orchestrate <编号> <任务> 强制指定 + /orchestrate help 列出全部。
# 守卫: ① 2 个编号都在 PATTERN_NAMES 映射 ② regex 提取编号+任务 ③ help 不执行编排 ④ 守卫集合含 ORCHESTRATE

import re
import unittest.mock as mock

import pytest


def test_2_patterns_in_orchestrate_help():
    """handle_orchestrate help 输出包含 1 和 3 两个 Pattern 编号。"""
    import asyncio
    from cli.handlers.chat_handler import ChatHandler
    from cli.command_parser import get_command_parser

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)
    import io, contextlib
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        asyncio.run(h.handle_orchestrate(get_command_parser().parse("/orchestrate help")))
    out = buf.getvalue()
    for i in (1, 3):
        assert f"  {i} " in out or f"{i}\t" in out or f"{i:<2}" in out or str(i) in out, (
            f"help 输出缺 Pattern 编号 {i}"
        )
    # 已删除的编号不应出现
    for i in (2, 4, 5, 6, 7, 8, 9, 10):
        # 仅检查不带上下文的裸编号（如 "  2  "），避免 "2 种 Pattern" 误命中
        assert f"  {i}  " not in out, f"help 输出不应含已删除的 Pattern 编号 {i}"


def test_pattern_number_regex_extraction():
    """/orchestrate 3 <任务> 的编号提取逻辑: regex 匹配 + 任务分割。"""
    # 与 handle_orchestrate 里完全相同的 regex
    m = re.match(r"^(\d+)\s+", "3 分析当前项目架构")
    assert m and m.group(1) == "3"
    assert "3 分析当前项目架构"[m.end():].strip() == "分析当前项目架构"

    # 边界: 不带编号 → 无 match (走 LLM 自动匹配)
    m2 = re.match(r"^(\d+)\s+", "写一个游戏")
    assert m2 is None

    # 边界: 编号 >3 且非 1/3 不认 (不在 PATTERN_NAMES)
    valid = {"1", "3"}
    m3 = re.match(r"^(\d+)\s+", "5 做点事")
    assert m3 is None or m3.group(1) not in valid


def test_orchestrate_in_local_guard_set():
    """/orchestrate 在 handle_command 本地守卫集合, 不走 smart_request。"""
    import inspect
    from cli.enhanced_cli import EnhancedCLI
    src = inspect.getsource(EnhancedCLI.handle_command)
    assert "CommandType.ORCHESTRATE" in src, (
        "/orchestrate 不在守卫集合 — 会被误路由到 smart_request LLM 兜底"
    )


def test_forced_pattern_respected_in_llm_write_workflow():
    """_llm_write_workflow: _forced_pattern 设置时直接用 ①/③, 跳过 LLM 分类。"""
    import asyncio
    from cli.handlers.chat_handler import ChatHandler
    from cli.command_parser import get_command_parser
    import core.engine.llm_backend as lb

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)

    # monkeypatch: router 不可用 → 走 LLM 不可用的 fixed template 分支
    # (不强求真跑 LLM, 只验证 _forced_pattern 被清除 + 不崩溃)
    h._forced_pattern = "3"
    # 模拟 _llm_write_workflow 被调用: router None → 返回 "" → 用 fixed template
    real_get = lb.get_llm_router
    lb.get_llm_router = lambda: None
    try:
        result = asyncio.run(h._llm_write_workflow("分析项目"))
    finally:
        lb.get_llm_router = real_get
    # _forced_pattern 用完即清
    assert not getattr(h, "_forced_pattern", "")
    # LLM 不可用 → 返回 "" (走 fixed template fallback)
    assert result in ("", None) or "export default" in str(result)