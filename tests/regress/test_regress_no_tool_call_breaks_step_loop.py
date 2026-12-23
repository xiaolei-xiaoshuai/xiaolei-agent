"""回归守卫: 纯文本回复必须结束当前步骤循环，不能空转到 15 步。

2026-10-23 DeepSeek 真机实测:
  一个 1500 文件的定位任务，第 2 步 `search_files` 已拿到正确文件/行号，
  LLM 下一步返回纯文本答案（无 tool_calls）。主循环却继续在同一轮里调用
  LLM 13 次，直到 `Step 15/15` 才把答案交给轮末 goal-round；耗时 60~70s，
  且定位任务被 stall guard 判成 `idle_round_limit` / `success=False`。

根因:
  `run_react` 的步骤循环只检查 plan / middleware / update_goal，没有在
  “本步没有工具调用” 时 break。轮末的 goal-round / 完成门本来就要处理
  “纯文本 = 本轮完成”，但步骤循环先空转了剩余步数。

修复:
  `on_llm_invoke` 之后记录本步是否真的有 `_pending_tool_calls`；执行完
  （无工具时是 no-op）`on_tool_invoke` 后立刻 break，让轮末统一裁决。
"""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.engine.llm_backend import _StreamReply
from core.multi_agent_v2.agents.react_core import run_react


class _MinimalRegistry:
    """只提供 run_react 需要的最小工具面；本用例不需要真实工具。"""

    def __init__(self):
        self._tools = {}

    async def get_tools_for_task(self, *args, **kwargs):
        return []


@pytest.mark.asyncio
async def test_pure_text_reply_does_not_consume_all_steps():
    calls = 0

    async def _stream_compat(messages, **kwargs):
        nonlocal calls
        calls += 1
        return _StreamReply("这是最终答案，任务已经完成。")

    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    router.get_model.return_value = "mock"
    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    router.chat = AsyncMock(return_value="这是最终答案，任务已经完成。")
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")

    with patch(
        "core.engine.llm_backend.get_llm_router", return_value=router
    ), patch(
        "core.multi_agent_v2.tools.tool_registry.get_tool_registry",
        return_value=_MinimalRegistry(),
    ), patch(
        "core.multi_agent_v2.agents.react_core.ReActCoreMiddleware.on_start",
        new=AsyncMock(),
    ):
        result = await run_react("只回复一句最终答案", max_rounds=1)

    assert result.get("exit_reason") == "completed_with_answer", result
    assert result.get("success") is True, result
    # 修复前：同一轮会重复调用 15 次（max_steps_per_round）
    assert calls == 1, f"纯文本回复后仍在步骤循环空转: {calls} 次 LLM 调用"


def test_step_loop_break_present_after_tool_invoke():
    """源码接线守卫：无工具调用时必须有 break，且位于 on_tool_invoke 之后。"""
    src_path = (
        Path(__file__).parent.parent.parent
        / "core/multi_agent_v2/agents/react_core.py"
    )
    src = src_path.read_text(encoding="utf-8")
    start = src.index("while steps_in_round < max_steps")
    end = src.index("# 每轮完成（步骤循环结束）", start)
    body = src[start:end]
    invoke_pos = body.index("await chain.on_tool_invoke(ctx)")
    break_pos = body.index("if not _step_had_tools:", invoke_pos)
    assert break_pos > invoke_pos
    assert "break" in body[break_pos:break_pos + 200]
