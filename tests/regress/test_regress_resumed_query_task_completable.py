"""回归守卫: M6 压测修复 (2026-09-23) — 续接任务不再无条件强制产出型

旧逻辑 `or _goal_resumed` 让查询类任务 (如"解释一下某某") 被误杀一次后:
续接 → 被强制当产出任务 → 逼着交文件 → 交不出 → 再 idle_round_limit → 再杀
("中断→续接→再中断"循环的结构性来源, 本轮测试实证复现)。

修复: 只有"原始任务本身是产出型"才随续接保留产出门; 查询类续接可文本完成。
同时钉住对称面: 产出型任务续接仍必须有交付物, 不被削弱。
"""
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents import goal_store
from core.multi_agent_v2.agents.react_core import run_react

_QUERY_TASK = "解释一下量子纠缠原理"
_PROD_TASK = "写一份量子纠缠分析报告"

# 有实质内容的文本回复 (>20 字, 非进行时意图) → 可成为 final_answer
_TEXT_REPLIES = [
    "分析", "步骤|测|read_file",
    "量子纠缠是两个粒子之间存在强关联的量子现象，测量一个会影响另一个。",
    "量子纠缠是两个粒子之间存在强关联的量子现象，测量一个会影响另一个。",
]


def _make_router(replies):
    from core.engine.llm_backend import LLMResponse, _StreamReply

    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    it = iter(replies)

    async def _chat_stream(messages, **kwargs):
        return LLMResponse(content=next(it, "任务已完成，这是最终答案。"), tool_calls=None)

    router.chat_structured_stream = AsyncMock(side_effect=_chat_stream)
    router.chat = AsyncMock(side_effect=lambda msgs, **kw: next(it, "任务已完成，这是最终答案。"))

    async def _stream_compat(messages, **kwargs):
        reply = _StreamReply(next(it, "任务已完成，这是最终答案。"))
        reply.truncated = False
        return reply

    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    router.chat_structured = AsyncMock(
        side_effect=lambda m, **kw: LLMResponse(content=next(it, "任务已完成，这是最终答案。"), truncated=False))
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
    _lb.get_llm_router.return_value = _make_router([])
    _rc.ReActCoreMiddleware.on_start.side_effect = lambda ctx: setattr(
        ctx, '_tool_cache', list(reg._tools.values())
    ) or None
    yield
    for p in (p1, p2, p3):
        p.stop()


def _set_replies(replies):
    import core.engine.llm_backend as _lb
    _lb.get_llm_router.return_value = _make_router(list(replies))


@pytest.fixture
def goals_dir(tmp_path, monkeypatch):
    d = tmp_path / "goals"
    monkeypatch.setattr(goal_store, "GOALS_DIR", str(d))
    return d


def _goal_files(d):
    return [p.name for p in d.glob("*.json") if not p.name.startswith(".")]


def _save_one(d, task, exit_reason="middleware_kill_plan"):
    goal_store.save_unfinished_goal({
        "task": task, "exit_reason": exit_reason,
        "rounds_done": 3, "max_rounds": 10,
        "blocked_reason": "压测", "files_written": [],
    })


@pytest.mark.asyncio
async def test_resumed_query_task_completes_by_text(goals_dir):
    """查询类任务被杀后续接: 文本即可完成 (旧 bug: 强制产出 → 必再 idle 杀)"""
    _save_one(goals_dir, _QUERY_TASK)
    _set_replies(_TEXT_REPLIES)
    result = await run_react(_QUERY_TASK)
    assert result.get("exit_reason") == "completed_with_answer", \
        f"查询类续接被强制产出型卡死 (循环根因): {result.get('exit_reason')}"
    assert _goal_files(goals_dir) == [], "完成类收尾应清掉旧快照"


@pytest.mark.asyncio
async def test_resumed_production_task_still_requires_deliverable(goals_dir):
    """对称面: 产出型任务续接仍必须有交付物 — 修复不得削弱产出门"""
    _save_one(goals_dir, _PROD_TASK)
    _set_replies(_TEXT_REPLIES)  # 纯文本, 无 write_file
    result = await run_react(_PROD_TASK)
    assert result.get("exit_reason") != "completed_with_answer", \
        "产出型任务无交付物不得文本放行 — 产出门被削弱"
    assert _goal_files(goals_dir), "未完成应保留快照供再续"
