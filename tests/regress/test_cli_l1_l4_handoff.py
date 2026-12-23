"""回归守卫: 2026-10-13 L1–L4 子代理失败交接卡 — CLI 端到端验证

根因/目标: 子代理失败后，主代理 tool result 的 output 里必须带
<subagent_handoff state=… session_id=…> 卡片（含 partial 断点 + error 原因 +
session_id），让主代理能接盘续做而非黑盒失败。

修复位置:
  - core/multi_agent_v2/agents/subspawn.py: _build_handoff(L40) / _render_handoff_card(L64)
    / _mechanical_last_words(L144) / _llm_last_words(L161) / task() 失败路径(L1705-1725)
  - core/multi_agent_v2/agents/react_core.py: on_tool_invoke(L2117) format_tool_result 调用
    + bound_tool_output(L2123-2124) 防截断

测试策略: hermetic（不烧 LLM 额度）
  - FakeRouter: 第1次 chat_stream_compat 回 task 工具调用 JSON，第2次回完成文本
  - Patch spawn_subagent 返回失败 dict（带 partial）→ 触发 L1/L2 卡片渲染路径
  - Patch react_core.format_tool_result 返回 result['result']['output']（绕过截断）
  - Patch output_bounder.bound_tool_output passthrough（防二次截断）
  - Patch get_llm_router / get_tool_registry

断言: FakeRouter 第2次调用的 messages 里含 <subagent_handoff> 标签
"""
import sys
import json
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.react_core import run_react


# ═══════════════════════════════════════════════════════════════════
# FakeRouter — 参考 test_regress_subagent_parent_state_isolation.py 的 _make_router
# ═══════════════════════════════════════════════════════════════════

def _make_router(replies):
    """构建 FakeRouter，从 replies 列表依次取回复"""
    from core.engine.llm_backend import LLMResponse, _StreamReply

    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    it = iter(replies)

    async def _chat_stream(messages, **kwargs):
        text = next(it, "done")
        return LLMResponse(content=text, tool_calls=None)

    router.chat_structured_stream = AsyncMock(side_effect=_chat_stream)
    router.chat = AsyncMock(side_effect=lambda msgs, **kw: next(it, "done"))

    async def _stream_compat(messages, **kwargs):
        reply = _StreamReply(next(it, "done"))
        reply.truncated = False
        return reply

    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    router.chat_structured = AsyncMock(
        side_effect=lambda m, **kw: LLMResponse(content=next(it, "done"), truncated=False))
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")
    return router


# ═══════════════════════════════════════════════════════════════════
# 工具调用 JSON — 第1次 LLM 回复，触发 task 工具
# ═══════════════════════════════════════════════════════════════════

_TASK_TOOL_JSON = json.dumps({
    "tool_calls": [{
        "type": "function",
        "function": {
            "name": "task",
            "arguments": {
                "description": "测试子代理",
                "prompt": "分析项目结构",
                "subagent_type": "analyze",
                # 2026-11-09 语义迁移: tool_executor._model_timeout 起所有工具调用必须
                # 显式带 timeout (Commit 1 "工具超时交给大模型", 无缺省)。此处只补 fixture,
                # 断言 (交接卡渲染) 语义不变。
                "timeout": 300,
            },
        },
    }]
}, ensure_ascii=False)


# ═══════════════════════════════════════════════════════════════════
# 失败 dict — patch spawn_subagent 返回
# ═══════════════════════════════════════════════════════════════════

_FAILED_SUBAGENT_RESULT = {
    "success": False,
    "session_id": "test-sid-handoff-001",
    "error": "模拟子代理执行失败",
    "state": "error",
    "partial": {
        "did_read": ["/tmp/test_read.py"],
        "did_write": ["/tmp/test_write.py"],
        "rounds_done": 3,
        "phase": "exploring",
    },
    "output": "",
    "elapsed": 1.5,
    "artifacts_dir": "",
}


# ═══════════════════════════════════════════════════════════════════
# 自建 ToolRegistry — 带真 task handler
# ═══════════════════════════════════════════════════════════════════

def _make_reg():
    """构建带真 task handler 的 ToolRegistry"""
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, ToolDefinition

    reg = ToolRegistry()

    # task 工具 — 指向真 _handle_task
    from core.multi_agent_v2.agents.subagent.tool_handler import _handle_task
    task_def = ToolDefinition(
        name="task",
        tool_name="task",
        server="__builtin__",
        description="Spawn sub-agent",
        parameters={"type": "object", "properties": {}},
        handler=_handle_task,
    )
    reg._tools["task"] = task_def

    # read_file / write_file — 占位（避免中间件报错）
    for name in ("read_file", "write_file"):
        m = ToolDefinition(
            name=name, tool_name=name, server="__builtin__",
            description=f"Tool {name}",
            parameters={"type": "object", "properties": {}},
            handler=AsyncMock(return_value={"success": True, "data": "ok"}),
        )
        reg._tools[name] = m

    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))
    return reg


# ═══════════════════════════════════════════════════════════════════
# 测试
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_l1_l4_handoff_card_in_tool_result():
    """L1/L2 交接卡: 子代理失败后，主代理 tool result 的 output 里带 <subagent_handoff>

    验证路径:
      run_react → on_llm_invoke (LLM 第1次回复 = task 工具调用 JSON)
      → on_tool_invoke (执行 task → spawn_subagent 失败 → 渲染卡片到 output)
      → on_llm_invoke (LLM 第2次回复 = 完成文本)
      → 断言 FakeRouter 第2次调用的 messages 里含 <subagent_handoff>
    """
    # 第1次: task 工具调用 JSON; 第2次: 完成文本
    replies = [_TASK_TOOL_JSON, "done"]
    router = _make_router(replies)
    reg = _make_reg()

    # Patch format_tool_result — 返回 result['result']['output']（绕过截断）
    import core.multi_agent_v2.agents.react_core as rc
    original_fmt = rc.format_tool_result

    def _fake_format(name, result, success, arguments):
        if isinstance(result, dict) and "output" in result:
            return result["output"]
        return original_fmt(name, result, success, arguments)

    # Patch bound_tool_output — passthrough
    import core.multi_agent_v2.agents.output_bounder as ob
    original_bound = ob.bound_tool_output

    def _passthrough_bound(tool_name, text):
        return text

    # Patch spawn_subagent — 返回失败 dict
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    original_spawn = spawn_mod.spawn_subagent

    async def _fake_spawn(**kwargs):
        return dict(_FAILED_SUBAGENT_RESULT)

    # Patch ReActCoreMiddleware.on_start — 避免真实初始化
    original_on_start = rc.ReActCoreMiddleware.on_start

    async def _mock_on_start(self, ctx):
        ctx._tool_cache = list(reg._tools.values())
        return None

    with patch("core.engine.llm_backend.get_llm_router", return_value=router), \
         patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry", return_value=reg), \
         patch.object(rc, "format_tool_result", side_effect=_fake_format), \
         patch.object(ob, "bound_tool_output", side_effect=_passthrough_bound), \
         patch.object(spawn_mod, "spawn_subagent", side_effect=_fake_spawn), \
         patch.object(rc.ReActCoreMiddleware, "on_start", new=_mock_on_start):

        result = await run_react("测试子代理交接", max_rounds=3)

    # 断言: FakeRouter 第2次调用的 messages 里含 <subagent_handoff>
    assert router.chat_stream_compat.call_count >= 2, \
        f"Expected ≥2 LLM calls, got {router.chat_stream_compat.call_count}"

    # 第2次调用的 messages
    call_args_list = router.chat_stream_compat.call_args_list
    second_call_msgs = call_args_list[1].args[0]  # 第2次调用的 messages 参数

    # 在 messages 里找含 <subagent_handoff> 的消息
    all_text = json.dumps(second_call_msgs, ensure_ascii=False)
    assert "<subagent_handoff>" in all_text, \
        f"<subagent_handoff> not found in 2nd LLM call messages.\nMessages: {all_text[:2000]}"
    assert "test-sid-handoff-001" in all_text, \
        "session_id not found in handoff card"
