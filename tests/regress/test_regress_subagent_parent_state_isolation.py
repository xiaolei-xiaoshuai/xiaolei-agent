"""回归守卫: 2026-09-22 压测修复 — 父代理状态隔离 (spawn._parent_state 全局)

两个必须同时成立的行为 (单一来源: react_core 主循环 + run_react 收尾):
  1. 子代理 run_react(is_subagent=True) 不得覆写主代理的 _parent_state
     — 否则主代理后续 spawn 的子代理会拿到"上一个子代理"的任务上下文 (跨代理污染)。
  2. 顶层 run_react(is_subagent=False) 收尾必须调 clear_parent_state() 清全局
     — 否则下一个顶层任务的子代理会继承上一个任务的旧任务文本/旧工具结果,
     既污染子代理 LLM 输入, 又让按文本判定的路由/去重机制误触发。
"""
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.react_core import run_react
from core.multi_agent_v2.agents.subagent import spawn as spawn_mod

# 文本轮次回复模式 (与 tests/v2/test_react_core_mock.py 同款, 快速收尾):
#   plan take1 / take2 + round1×2 + round2 → completed_with_answer
_IDLE_REPLIES = ["分析", "步骤|测|read_file", "思考中", "还在想", "没想好"]


# ═══════════════════════════════════════════════════════════════════
# mock harness (test_react_core_mock 同款最小版: mock LLM + 内置工具)
# ═══════════════════════════════════════════════════════════════════

def _make_router(replies):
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


def _make_reg():
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, ToolDefinition

    reg = ToolRegistry()
    for name, props in (
        ("read_file", {"path": {"type": "string"}}),
        ("write_file", {"path": {"type": "string"}, "content": {"type": "string"}}),
    ):
        m = ToolDefinition(
            name=name, tool_name=name, server="__builtin__",
            description=f"Tool {name}",
            parameters={"type": "object", "properties": props, "required": [list(props)[0]]},
            handler=AsyncMock(return_value={"ok": True, "data": "x"}),
        )
        reg._tools[name] = m
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))
    return reg


@pytest.fixture(autouse=True)
def _mock_all():
    reg = _make_reg()
    p1 = patch("core.engine.llm_backend.get_llm_router")
    p2 = patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry", return_value=reg)
    p3 = patch("core.multi_agent_v2.agents.react_core.ReActCoreMiddleware.on_start", new=AsyncMock())
    for p in (p1, p2, p3):
        p.start()
    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    _lb.get_llm_router.return_value = _make_router(list(_IDLE_REPLIES))
    _rc.ReActCoreMiddleware.on_start.side_effect = lambda ctx: setattr(
        ctx, '_tool_cache', list(reg._tools.values())
    ) or None
    yield
    for p in (p1, p2, p3):
        p.stop()


def _set_replies(replies):
    import core.engine.llm_backend as _lb
    it = iter(replies)
    _lb.get_llm_router().chat = AsyncMock(side_effect=lambda msgs, **kw: next(it, "done"))


@pytest.fixture
def _restore_parent_state():
    saved = dict(spawn_mod._parent_state)
    yield
    spawn_mod._parent_state = saved


# ═══════════════════════════════════════════════════════════════════
# 1. 子代理不得覆写主代理父状态
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_subagent_run_does_not_overwrite_parent_state(_restore_parent_state):
    # 主代理执行中: 父状态指向任务 A
    spawn_mod.set_parent_state(task_description="任务A-主代理")
    _set_replies(list(_IDLE_REPLIES))
    # 子代理以自己的任务跑 run_react — 不得改写 _parent_state
    result = await run_react("任务B-子代理", is_subagent=True)
    assert result.get("iterations", 0) >= 1
    assert spawn_mod._parent_state.get("task") == "任务A-主代理", \
        "子代理覆写了主代理的父状态 — 后续 spawn 会拿到子代理上下文 (跨代理污染)"


# ═══════════════════════════════════════════════════════════════════
# 2. 顶层收尾清全局
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_top_level_run_finishes_with_cleared_parent_state(_restore_parent_state):
    spawn_mod.set_parent_state(task_description="任务A-上一任务")
    _set_replies(list(_IDLE_REPLIES))
    # 顶层任务收尾: 执行中会写入任务C的状态, 结束时必须清空
    result = await run_react("任务C-顶层")
    assert result.get("iterations", 0) >= 1
    assert spawn_mod._parent_state == {}, \
        f"顶层收尾后父状态未清空, 下一任务子代理将继承旧上下文: {dict(spawn_mod._parent_state)}"


@pytest.mark.asyncio
async def test_subagent_run_does_not_clear_parent_state(_restore_parent_state):
    """对称面: 子代理收尾不清全局 (清是顶层独占语义, 子代理清了会丢掉主代理的父状态)"""
    spawn_mod.set_parent_state(task_description="任务A-主代理")
    _set_replies(list(_IDLE_REPLIES))
    result = await run_react("任务B-子代理", is_subagent=True)
    assert result.get("iterations", 0) >= 1
    assert spawn_mod._parent_state.get("task") == "任务A-主代理"


def test_clear_parent_state_resets_global(_restore_parent_state):
    """clear_parent_state 单一语义: 置空 + 上下文块随即变空 (子代理不再继承旧任务)"""
    spawn_mod.set_parent_state(task_description="旧任务文本")
    assert spawn_mod._build_parent_context() != ""
    spawn_mod.clear_parent_state()
    assert spawn_mod._parent_state == {}
    assert spawn_mod._build_parent_context() == ""
