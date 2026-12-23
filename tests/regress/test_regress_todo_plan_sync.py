"""回归守卫: write_todos 与 PlanStep 状态同步 (2026-11-15)。

根因: write_todos 维护 ctx.active_todos，计划步骤在 ctx.plan（PlanStep 列表）。
两套系统可不一致：agent 可把 todo 全标 completed，而 ctx.plan 里仍有 pending
步骤，或匹配失败新建脏步骤。

修法: _handle_write_todos 按 content 将 todo 与 ctx.plan 步骤匹配（精确→包含→
词汇重叠），同步状态（completed→done, in_progress→running, pending→pending,
failed→failed）；无匹配的 todo 作为新 PlanStep 追加。

守卫 (4 例):
  1. write_todos completed→PlanStep done；in_progress→running；pending→pending；
     failed→failed（双向一致）。
  2. 无匹配的 todo → 作为新 PlanStep 追加（index 递增）。
  3. todo 与 plan 状态一致：标 completed 后对应 step 也是 done。
  4. 无 ctx / 无 plan 时退化，不崩溃，active_todos 仍记录。
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402
from core.multi_agent_v2.tools.tool_result import ok  # noqa: E402


def _step(index, description, status="pending"):
    return SimpleNamespace(index=index, description=description, status=status)


def _ctx(plan=None, todos=None, session_id="s1"):
    return SimpleNamespace(
        plan=plan or [],
        active_todos=todos or [],
        session_id=session_id,
        tool_results=[],
    )


# ── 测试 1: 状态双向同步 ──


def test_todo_status_syncs_to_plan_step():
    """completed→done, in_progress→running, pending→pending, failed→failed。"""
    plan = [
        _step(1, "读取配置", "pending"),
        _step(2, "写解法", "pending"),
        _step(3, "跑测试", "pending"),
        _step(4, "提交", "pending"),
    ]
    ctx = _ctx(plan=plan)
    asyncio.run(
        tr._handle_write_todos(
            {
                "todos": [
                    {"content": "读取配置", "status": "completed"},
                    {"content": "写解法", "status": "in_progress"},
                    {"content": "跑测试", "status": "pending"},
                    {"content": "提交", "status": "failed"},
                ]
            },
            ctx,
        )
    )
    assert plan[0].status == "done", f"completed 应映射 done: {plan[0].status}"
    assert plan[1].status == "running", f"in_progress 应映射 running: {plan[1].status}"
    assert plan[2].status == "pending", f"pending 应保持 pending: {plan[2].status}"
    assert plan[3].status == "failed", f"failed 应映射 failed: {plan[3].status}"
    # active_todos 也应原样记录
    assert len(ctx.active_todos) == 4
    assert ctx.active_todos[0]["status"] == "completed"


# ── 测试 2: 无匹配时新建 PlanStep ──


def test_unmatched_todo_creates_new_plan_step():
    """无法匹配到现有步骤的 todo → 作为新计划步骤追加，index 递增。"""
    plan = [_step(1, "读取配置", "pending")]
    ctx = _ctx(plan=plan)
    asyncio.run(
        tr._handle_write_todos(
            {
                "todos": [
                    {"content": "读取配置", "status": "completed"},
                    {"content": "编写额外的清理脚本", "status": "in_progress"},
                ]
            },
            ctx,
        )
    )
    assert len(plan) == 2, f"应新建 1 个步骤, 实际 {len(plan)}"
    assert plan[1].description == "编写额外的清理脚本", plan[1].description
    assert plan[1].status == "running", f"新建 in_progress 应为 running: {plan[1].status}"
    assert plan[1].index == 2, f"新建步骤 index 应递增: {plan[1].index}"


# ── 测试 3: todo 与 plan 状态一致 ──


def test_todo_and_plan_consistent_after_completed():
    """标 completed 后，对应 PlanStep 必须也是 done（双向一致，不得出现 todo 全
    green 而 plan 仍 pending 的脏状态）。"""
    plan = [_step(1, "生成 sort_py_code.py", "pending")]
    ctx = _ctx(plan=plan)
    ctx.tool_results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/sort_py_code.py"}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }]
    asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "生成 sort_py_code.py", "status": "completed"}]},
            ctx,
        )
    )
    assert ctx.active_todos[0]["status"] == "completed"
    assert plan[0].status == "done", (
        f"todo completed 但 plan step 不是 done: todo={ctx.active_todos[0]['status']}, "
        f"plan={plan[0].status}"
    )


# ── 测试 4: 无 ctx / 无 plan 时退化 ──


def test_no_ctx_or_no_plan_degrades_gracefully():
    """无 ctx 时退化为纯确认，不崩溃；无 plan 时只记 active_todos，不新建步骤。"""
    # 无 ctx
    result = asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "测试项", "status": "completed"}]}, None
        )
    )
    assert ok(result), result
    assert "任务清单已更新" in result["data"], result["data"]

    # 有 ctx 但无 plan（[] 为空）→ 不新建步骤，只记 active_todos
    ctx = _ctx(plan=[])
    asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "自由项", "status": "completed"}]}, ctx
        )
    )
    assert ctx.active_todos[0]["status"] == "completed"
    assert ctx.plan == []  # 无现成步骤可匹配，不凭空新建 plan
