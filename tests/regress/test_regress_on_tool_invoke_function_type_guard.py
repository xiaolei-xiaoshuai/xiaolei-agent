"""回归: on_tool_invoke 不得因 tool_call.function 为非 dict (如字符串)
而抛 'str' object has no attribute 'get' (react_core.py on_tool_invoke 多站点)。

根因 (2026-12-15): LLM 可能返回 tool_calls 其中 function 字段为非 dict 值，
导致 _tc.get("function", {}).get("name") 在 on_tool_invoke 的 dedup 后多个站点
（assistant 消息构建、工具标签显示、步骤意图、结果处理）抛
'str' object has no attribute 'get'。

修法: 在 on_tool_invoke 去重后统一将 function 归一为 dict；
并在 on_llm_invoke 的 parse_tool_calls 后追加同款防御（defense in depth）。

修复位置: core/multi_agent_v2/agents/react_core.py
  - on_llm_invoke: parse_tool_calls 后归一 function (L~6712)
  - on_tool_invoke: dedup 后归一 function (L~7034)
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware

_mw = ReActCoreMiddleware()


def _make_ctx(tool_calls, react_depth=0):
    """构建最小可运行的 RunContext，_pending_tool_calls 由调用方注入。"""
    ctx = RunContext(task_description="test function type guard")
    ctx._pending_tool_calls = tool_calls
    ctx._pending_reply = ""
    ctx.react_depth = react_depth
    ctx.max_concurrent_tools = 4
    ctx._conversation_history = []
    ctx._is_subagent = False
    ctx.tool_results = []
    ctx._chain = MagicMock()
    ctx.session_id = "test_sid"
    ctx._tool_cache = []
    ctx._filtered_tools = []
    ctx.max_iterations = 50
    ctx._done_tools = []
    ctx._deferred_tool_messages = []
    return ctx


@pytest.mark.asyncio
async def test_on_tool_invoke_function_is_string():
    """function 为字符串不应导致 'str' object has no attribute 'get'。

    修复前: _tc.get("function", {}).get("name") 于 function 为 str 时崩溃。
    修复后: function 被归一为 dict，后续 .get("name") 安全，工具被视为
    未知名称后优雅处理（不抛异常）。
    """
    with patch(
        "core.multi_agent_v2.agents.react_core.execute_tool_calls_parallel",
        AsyncMock(return_value=[{"success": True, "result": "ok"}]),
    ):
        ctx = _make_ctx(
            [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": "not_a_dict",
                },
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "write_file", "arguments": {}},
                },
            ]
        )
        # 不应抛 'str' object has no attribute 'get'
        await _mw.on_tool_invoke(ctx)

    # 两个 tool_call 都应进入历史（function 非 dict 的会被归一为 {}，name 为 ""）
    assistant_msgs = [
        m for m in ctx._conversation_history if m.get("role") == "assistant"
    ]
    assert assistant_msgs, "assistant 消息应进入对话历史"
    tc_list = assistant_msgs[0].get("tool_calls", [])
    assert len(tc_list) == 2, f"两个 tool_call 都应保留，实际 {len(tc_list)}"
    # function 非 dict 的那条 name 应为 ""（归一后）
    assert tc_list[0]["function"]["name"] == ""
    assert tc_list[1]["function"]["name"] == "write_file"


@pytest.mark.asyncio
async def test_on_tool_invoke_function_is_none():
    """function 为 None 同样不应崩溃。"""
    with patch(
        "core.multi_agent_v2.agents.react_core.execute_tool_calls_parallel",
        AsyncMock(return_value=[{"success": True, "result": "ok"}]),
    ):
        ctx = _make_ctx(
            [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": None,
                },
            ]
        )
        await _mw.on_tool_invoke(ctx)

    assistant_msgs = [
        m for m in ctx._conversation_history if m.get("role") == "assistant"
    ]
    assert assistant_msgs
    tc_list = assistant_msgs[0].get("tool_calls", [])
    assert len(tc_list) == 1
    assert tc_list[0]["function"]["name"] == ""


@pytest.mark.asyncio
async def test_on_tool_invoke_normal_function_still_works():
    """正常 function 为 dict 的 tool_call 不受影响，name 正常传递。"""
    with patch(
        "core.multi_agent_v2.agents.react_core.execute_tool_calls_parallel",
        AsyncMock(return_value=[{"success": True, "result": "ok"}]),
    ):
        ctx = _make_ctx(
            [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": {"path": "a.txt"}},
                },
            ]
        )
        await _mw.on_tool_invoke(ctx)

    assistant_msgs = [
        m for m in ctx._conversation_history if m.get("role") == "assistant"
    ]
    assert assistant_msgs
    tc_list = assistant_msgs[0].get("tool_calls", [])
    assert len(tc_list) == 1
    assert tc_list[0]["function"]["name"] == "read_file"
