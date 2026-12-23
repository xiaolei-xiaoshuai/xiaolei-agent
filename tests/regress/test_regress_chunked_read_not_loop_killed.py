"""回归守卫: 分段读同一文件不得被判"相同工具调用重复"硬停 (2026-10-25)。

现场根因 (session d90aea1b):
  模型按 TASK.md 的要求先读题, 因为单次工具结果被 format_tool_result 截到
  2500 字符 (中间省略), 一个 258 行 / 9KB 的 pipeline.py 必须分 4~5 段读。
  Layer 1 的哈希对 read_file 做"行区间分桶到 200 行块"归一化
  (_normalize_read_file_args), 于是 offset=0/40/80/120/160 全部哈希成同一次调用;
  第 5 段命中 hard_limit=5 时, 本该由 _repeats_had_new_info 救回 ("每次结果都有
  新内容 = 分段/翻页读取"), 但它的查表键是**精确参数** (_call_key), 新 offset 的
  桶必然为空 → rescue 永远不触发 → 模型一行代码都没改就被终止, 收尾还如实说
  "所有工具结果都被截断"。

修复 (middlewares.py):
  _record_call_digest 额外按 (read_file, 绝对路径) 记一份结果指纹;
  _repeats_had_new_info 同时查精确 key 和路径 key。同文件出现过 >=2 种不同结果
  = 真在分段读 → 不判死; 同一调用拿到同样结果仍只有 1 种 → 照杀。

守卫目标:
  1) 同文件 5 段不同 offset、内容各不相同 → 不得 interrupted (旧实现硬停)。
  2) 红线不退让: 同一调用 5 次、结果一模一样 → 仍 hard kill。
  3) 红线不退让: 同文件 5 段不同 offset, 但读到的是空/相同内容 → 仍 hard kill。
"""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware


def _read_pending(path, offset=0, limit=40):
    return [{
        "function": {
            "name": "read_file",
            "arguments": json.dumps(
                {"path": str(path), "offset": offset, "limit": limit},
                ensure_ascii=False,
            ),
        }
    }]


def _read_result(path, offset=0, limit=40, body="ok"):
    return {
        "tool_call": {
            "name": "read_file",
            "arguments": {"path": str(path), "offset": offset, "limit": limit},
        },
        "success": True,
        "result": body,
    }


async def _round(mw, ctx, pending, result):
    """一个 ReAct 回合: LLM 发 pending → plan_check → 结果落账。"""
    ctx._pending_tool_calls = pending
    hook = await mw.on_plan_check(ctx)
    ctx.tool_results.append(result)
    ctx._pending_tool_calls = []
    return hook


@pytest.mark.asyncio
async def test_chunked_reads_of_same_file_not_hard_killed(tmp_path):
    """同文件 5 段、内容各不相同 → 是正常分段读, 不得硬停。"""
    f = tmp_path / "pipeline.py"
    f.write_text("\n".join(f"line {i}" for i in range(258)))

    mw = LoopDetectionMiddleware(warn_threshold=99, hard_limit=5)
    ctx = RunContext("读代码任务")
    ctx.tool_results = []

    hook = None
    for i, offset in enumerate([0, 40, 80, 120, 160]):
        hook = await _round(
            mw, ctx,
            _read_pending(f, offset),
            _read_result(f, offset, body=f"segment {i} unique content {offset}"),
        )

    assert ctx.interrupted is False, (
        "分段读同一文件被当成'相同工具调用重复 5 次'硬停 — "
        "rescue 按精确 offset 查指纹, 永远看不到同文件的历史结果"
    )
    assert hook is not None and hook.jump_to != "end"
    assert "强制停止" not in (ctx.interrupted_reason or "")


@pytest.mark.asyncio
async def test_identical_call_with_identical_result_still_killed(tmp_path):
    """红线: 同一调用重复 5 次、结果一模一样 → 仍硬停。"""
    f = tmp_path / "pipeline.py"
    f.write_text("same\n")

    mw = LoopDetectionMiddleware(warn_threshold=99, hard_limit=5)
    ctx = RunContext("死循环任务")
    ctx.tool_results = []

    hook = None
    for _ in range(5):
        hook = await _round(
            mw, ctx,
            _read_pending(f, 0),
            _read_result(f, 0, body="同一段同样的内容"),
        )

    assert ctx.interrupted is True, "同一调用同结果 5 次必须硬停 — 守卫被削弱"
    assert hook is not None and hook.jump_to == "end"
    assert "强制停止" in ctx.interrupted_reason


@pytest.mark.asyncio
async def test_different_offsets_same_result_still_killed(tmp_path):
    """红线: offset 一直变但读回的内容相同 (空读/翻页到头) → 无新信息, 仍硬停。"""
    f = tmp_path / "pipeline.py"
    f.write_text("same\n")

    mw = LoopDetectionMiddleware(warn_threshold=99, hard_limit=5)
    ctx = RunContext("空转翻页")
    ctx.tool_results = []

    hook = None
    for offset in [0, 40, 80, 120, 160]:
        hook = await _round(
            mw, ctx,
            _read_pending(f, offset),
            _read_result(f, offset, body="(空)"),
        )

    assert ctx.interrupted is True, "换 offset 但结果没变 = 没有新信息, 必须仍硬停"
    assert hook is not None and hook.jump_to == "end"
