"""回归守卫: react_core 内 _reply_text / _reasoning 变量未绑定崩溃 (2026-10-18 实跑暴露)

根因:
  实跑 (MODEL=deepseek-chat / MODEL=agnes-3.0-flash, /run 任务) 子代理
  抛 UnboundLocalError: _reply_text。
  两个位置：
  1. react_core.py 中 `_reply_text` 和 `_reasoning` 只在 `if tool_calls:` 块内
     赋值，但后续 `if tool_calls:` 块内的 `_step_intent` 行（约行 2118）也引用它们；
     当 LLM 纯工具调用轮无 `_pending_reply` 时两个变量均未绑定 → 崩溃。
  2. `consecutive_idle_rounds > 0` 条件块外的 `_reply_text` / `_is_pending_or_ask`
     引用（约行 3372）：条件为 False 时变量未初始化 → 同样 UnboundLocalError。

  修复: 将 `_reply_text` / `_reasoning` 初始化提升到 `if tool_calls:` 块之前；
        将 `_reply_text = ""` 和 `_is_pending_or_ask = False` 初始值提到条件块之前。
"""
import ast
import inspect
import re
from pathlib import Path

import pytest

SOURCE_FILE = Path(__file__).parent.parent.parent / "core" / "multi_agent_v2" / "agents" / "react_core.py"


def _get_source():
    return SOURCE_FILE.read_text(encoding="utf-8")


def test_reply_text_initialized_before_tool_calls_block():
    """`_reply_text` 和 `_reasoning` 必须在 `if tool_calls:` 块之前初始化，
    这样后续引用它们的代码行不会 UnboundLocalError。"""
    src = _get_source()
    # 找到 "先累积 assistant 消息" 注释附近的赋值
    # 检查：在 tool_calls 块引用 _step_intent 之前，_reply_text 和 _reasoning 必须已赋值
    m = re.search(
        r"reply\s*=\s*\(ctx\._pending_reply.*?\n.*?"
        r"reply_text\s*=\s*_reply.*?\n.*?"
        r"reasoning\s*=\s*\"\".*?\n",
        src, re.DOTALL
    )
    assert m is not None, "未在源码中找到 _reply_text/_reasoning 初始化语句"
    init_pos = m.end()
    # 找到 _step_intent 行（引用 _reasoning 和 _reply_text）
    step_intent_pos = src.find("_step_intent")
    assert step_intent_pos > 0, "未找到 _step_intent 行"
    assert init_pos < step_intent_pos, (
        "_reply_text/_reasoning 初始化位置必须在 _step_intent 引用之前"
    )


def test_reply_text_pre_initialized_outside_idle_condition():
    """`_reply_text = ""` 和 `_is_pending_or_ask = False` 必须在
    `consecutive_idle_rounds > 0` 条件块之前初始化，
    这样条件为 False 时外部引用不会 UnboundLocalError。

    定位策略：找到 `if getattr(ctx, 'consecutive_idle_rounds'` 那一行，
    然后检查该行之前（同一函数体内）是否已有 `_reply_text = ""` 预置初始化。
    """
    src = _get_source()
    idle_line_idx = src.find("if getattr(ctx, 'consecutive_idle_rounds'")
    assert idle_line_idx > 0, "未找到 consecutive_idle_rounds 条件行"
    # 在该条件行之前找 `_reply_text = ""` 预置（同作用域内最近的一个）
    pre_init_pos = src.rfind('_reply_text = ""', 0, idle_line_idx)
    assert pre_init_pos > 0, "条件行之前未找到 _reply_text = \"\" 预置初始化"
    # 预置必须在条件行之前，且与条件行距离合理（同一函数体，非跨函数）
    gap = idle_line_idx - pre_init_pos
    assert gap < 2000, f"预置初始化离条件行过远 (gap={gap})，可能不在同一函数体内"

    # _is_pending_or_ask = False 同样需在外部引用之前
    pre_ask_pos = src.rfind('_is_pending_or_ask = False', 0, idle_line_idx)
    assert pre_ask_pos > 0, "条件行之前未找到 _is_pending_or_ask = False 预置初始化"
    assert pre_ask_pos < idle_line_idx


def test_syntax_valid():
    """修改后的源码语法正确。"""
    src = _get_source()
    ast.parse(src)  # 抛异常则测试失败


def test_reasoning_initialized_outside_json_block():
    """`_reasoning = ""` 必须在 JSON 解析块之外（即 tool_calls 块之前）初始化。"""
    src = _get_source()
    # _reasoning = "" 出现位置必须早于 "if _reply.startswith" 块
    reasoning_pos = src.find('_reasoning = ""')
    json_parse_pos = src.find('if _reply.startswith("{")')
    assert reasoning_pos > 0, "未找到 _reasoning = \"\" 初始化"
    assert json_parse_pos > 0, "未找到 JSON 解析条件"
    assert reasoning_pos < json_parse_pos, (
        "_reasoning = \"\" 必须在 JSON 解析块之前初始化（当前在块内则未绑定风险）"
    )
