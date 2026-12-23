"""回归守卫: M6 压测修复 (2026-09-23) — goals 快照记账闭环

1. 完成类收尾必须真清掉本任务 goal 文件 — 旧代码 `clear_unfinished_goal()` 缺参,
   TypeError 被外层 except 静默吞掉 → 目录无界膨胀 (M6 实测 17→20)。
2. save/clear 统一按"剥掉续接后缀"的 task 哈希 task_id — kill→续接→再 kill
   不再每圈拆出带/不带后缀两个文件, 同一逻辑任务只占一个文件。
"""
import sys
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents import goal_store
from core.multi_agent_v2.agents.react_core import run_react

# 非产出型任务 (无"写/生成/分析"等产出词 → 文本回复即可 completed_with_answer),
# 但 normalize 后 >8 字 (过垃圾 goal 过滤门槛)
_TASK = "解释一下量子纠缠原理"
_SUFFIX = "（从上次断点继续：已完成的部分不要重做，先检查已有产物再补齐缺失部分）"
_RESUMED = _TASK + _SUFFIX

_IDLE_REPLIES = ["分析", "步骤|测|read_file", "思考中", "还在想", "没想好"]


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
    _lb.get_llm_router.return_value = _make_router(list(_IDLE_REPLIES))
    _rc.ReActCoreMiddleware.on_start.side_effect = lambda ctx: setattr(
        ctx, '_tool_cache', list(reg._tools.values())
    ) or None
    yield
    for p in (p1, p2, p3):
        p.stop()


def _set_replies(replies):
    """整 router 换新 iter — 引擎可能走 chat_structured_stream/chat_stream_compat,
    只换 .chat 会让其它入口继续吃旧 iter 的 'done' 兜底 (实测导致工具调用回复丢失)"""
    import core.engine.llm_backend as _lb
    _lb.get_llm_router.return_value = _make_router(list(replies))


@pytest.fixture
def goals_dir(tmp_path, monkeypatch):
    d = tmp_path / "goals"
    monkeypatch.setattr(goal_store, "GOALS_DIR", str(d))
    return d


def _goal_files(d):
    return sorted(p.name for p in d.glob("*.json") if not p.name.startswith("."))


def _save_one(d, task):
    goal_store.save_unfinished_goal({
        "task": task,
        "exit_reason": "middleware_kill_plan",
        "rounds_done": 3,
        "max_rounds": 10,
        "blocked_reason": "压测",
        "files_written": [],
    })


# ═══════════════════════════════════════════════════════════════════
# 1. 完成类收尾真清 goal 文件 (调用点回归: 缺参 TypeError 回归即红)
# ═══════════════════════════════════════════════════════════════════

_TASK_RUN = "解释一下量子纠缠的基本概念"  # 与 _TASK 不同 → 不命中 load, 走干净完成


@pytest.mark.asyncio
async def test_completed_run_calls_clear_with_task(goals_dir, monkeypatch):
    """调用点回归: 完成类收尾必须带 task 参数调 clear_unfinished_goal。
    旧代码 `clear_unfinished_goal()` 缺参 → TypeError 被外层 except 静默吞。
    """
    called = []
    real_clear = goal_store.clear_unfinished_goal

    def spy(task_description=""):
        called.append(task_description)
        return real_clear(task_description)

    monkeypatch.setattr(goal_store, "clear_unfinished_goal", spy)
    _set_replies(list(_IDLE_REPLIES))
    result = await run_react(_TASK_RUN)
    assert result.get("exit_reason") == "completed_with_answer", \
        f"干净任务应文本完成: {result.get('exit_reason')}"
    assert len(called) == 1 and called[0].strip() == _TASK_RUN, \
        f"完成类收尾未以任务文本调 clear (旧 bug: 缺参 TypeError 被吞): {called!r}"


@pytest.mark.asyncio
async def test_resumed_completed_run_clears_stale_snapshot(goals_dir):
    """完整闭环: 旧快照存在 + 续接完成(有交付物) → 旧快照被清掉, 不再残留目录。"""
    _save_one(goals_dir, _TASK)
    assert _goal_files(goals_dir), "前置: 旧快照应存在"
    _set_replies([
        "分析", "步骤|测|read_file",
        '{"type":"function","function":{"name":"write_file","arguments":{"path":"报告.txt","content":"结论"}}}',
        "已完成：报告已写入 报告.txt", "已完成：报告已写入 报告.txt", "已完成：报告已写入 报告.txt",
    ])
    result = await run_react(_TASK)
    assert result.get("iterations", 0) >= 1
    assert _goal_files(goals_dir) == [], \
        f"续接完成后旧快照未清除 (goals 膨胀根因之一): {_goal_files(goals_dir)}"

# ═══════════════════════════════════════════════════════════════════

def test_resume_suffix_shares_single_goal_file(goals_dir):
    _save_one(goals_dir, _TASK)
    _save_one(goals_dir, _RESUMED)
    assert len(_goal_files(goals_dir)) == 1, \
        f"同一逻辑任务不应拆成 {len(_goal_files(goals_dir))} 个文件 (后缀未归一化)"
    goal_store.clear_unfinished_goal(_RESUMED)
    assert _goal_files(goals_dir) == []
    _save_one(goals_dir, _RESUMED)
    goal_store.clear_unfinished_goal(_TASK)  # 反向: 无后缀清带后缀存的
    assert _goal_files(goals_dir) == []


# ═══════════════════════════════════════════════════════════════════
# 2026-10-26 真机: `-c` 续接完成的记账闭环
#   任务文本 = "继续上次未完成任务\n\n<任务接续>…原任务: X…</任务接续>"
#   旧实现只剥"（从上次断点继续"后缀 → clear 算出的 hash 与快照不一致，
#   完成也清不掉；续跑中保存还把"壳"存成新快照 → 下次 -c 接到壳，层层嵌套。
# ═══════════════════════════════════════════════════════════════════

_CONT_ORIGINAL = "把三份会议笔记合并成 merged.md"
_CONT_TEXT = (
    "继续上次未完成任务\n\n"
    "<任务接续> 上一次会话有一个任务被强制中断/未完成，请基于持久化状态继续：\n"
    f"原任务: {_CONT_ORIGINAL}\n"
    "中断前进度: 已读完 note1.md\n"
    "中断原因: middleware_kill (第 2/15 轮)\n</任务接续>"
)


def test_continuation_text_clears_original_goal(goals_dir):
    """完成时用续接文本 clear 必须命中原始快照（本次真机 bug）。"""
    _save_one(goals_dir, _CONT_ORIGINAL)
    assert _goal_files(goals_dir)
    goal_store.clear_unfinished_goal(_CONT_TEXT)
    assert _goal_files(goals_dir) == [], "续接完成没清掉原始快照"


def test_continuation_save_stores_original_task_not_shell(goals_dir):
    """续跑中保存快照必须落在原任务上，且 task 字段不存壳。"""
    goal_store.save_unfinished_goal({
        "task": _CONT_TEXT,
        "exit_reason": "idle_round_limit",
        "rounds_done": 3,
        "max_rounds": 15,
        "progress_note": "已写完 a 节",
        "files_written": [],
    })
    files = list(goals_dir.glob("*.json"))
    assert len(files) == 1, f"不应按壳再存一个文件: {_goal_files(goals_dir)}"
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["task"] == _CONT_ORIGINAL, f"快照存了壳而不是原任务: {data['task']!r}"
    # 之后两种写法都能清掉同一个文件
    goal_store.clear_unfinished_goal(_CONT_TEXT)
    assert _goal_files(goals_dir) == []
