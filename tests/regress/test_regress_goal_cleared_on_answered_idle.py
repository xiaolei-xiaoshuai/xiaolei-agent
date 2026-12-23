"""回归守卫: "答完就收尾"不能再留下未完成快照 (2026-10-26 真机)

现场: `python cli.py -c` 续接 → 模型没调 update_goal，直接给正文收尾
(exit_reason=idle_round_limit)。CLI 按 `_result_success` 判 success=True 正常显示，
但 goal_store 只认 4 个完成类 reason → 又存了一个"未完成"快照，任务文本是
"继续上次未完成任务 + <任务接续> 块"。下一次 `-c` 接到的就是自己的壳，
原任务层层嵌套，屏幕上 Request 回显一长串内部提示词。

修复: `_goal_completed()` 与 `_result_success()` 对齐 ——
idle_round_limit / loop_check_force_stop 只要给了正文就算完成，清掉快照。
"""
import pytest

from core.multi_agent_v2.agents.react_core import _goal_completed


@pytest.mark.parametrize("reason", [
    "plan_completed",
    "completed_with_answer",
    "agent_declared_complete",
    "deliverable_complete",
])
def test_hard_completion_reasons_clear_goal(reason):
    assert _goal_completed(reason, "答完了") is True


@pytest.mark.parametrize("reason", ["idle_round_limit", "loop_check_force_stop"])
def test_answered_soft_stop_clears_goal(reason):
    """有正文的软收尾 = 做完了（本次 bug 的核心）。"""
    assert _goal_completed(reason, "已完成，文件在 /tmp/a.md") is True


@pytest.mark.parametrize("reason", ["idle_round_limit", "loop_check_force_stop"])
def test_soft_stop_without_answer_keeps_goal(reason):
    """没正文的软收尾仍要留断点（下次还能续）。"""
    assert _goal_completed(reason, "") is False
    assert _goal_completed(reason, "   ") is False


def test_production_task_without_deliverable_is_not_completed():
    """对称面: 产出型任务零交付 + 软收尾 → 不算完成（快照留着再续）。"""
    import types

    ctx = types.SimpleNamespace(
        task_description="写一份量子纠缠分析报告",
        final_answer="量子纠缠是两个粒子之间存在强关联的量子现象，测量一个会影响另一个。",
        tool_results=[],
    )
    assert _goal_completed("idle_round_limit", ctx.final_answer, ctx) is False


def test_production_task_with_deliverable_is_completed():
    """写出文件后再软收尾 → 算完成（本次真机 merged.md 场景）。"""
    import types

    ctx = types.SimpleNamespace(
        task_description="写一份量子纠缠分析报告",
        final_answer="报告已写入 report.md。",
        tool_results=[{"tool_call": {"name": "write_file"}, "success": True}],
    )
    assert _goal_completed("idle_round_limit", ctx.final_answer, ctx) is True


@pytest.mark.parametrize("reason", [
    "missing_deliverable",
    "data_reference_missing",
    "completion_contract_unmet",
    "verification_failed",
    "agent_declared_blocked",
    "middleware_kill",
    "round_limit",
    "no_progress_8_rounds",
    "",
])
def test_unfinished_reasons_keep_goal(reason):
    assert _goal_completed(reason, "有些正文") is False


def test_persistence_block_uses_the_shared_verdict():
    """静态锚: goal 持久化不能再写死 4 个 reason 的列表。"""
    from pathlib import Path
    src = (Path(__file__).parent.parent.parent
           / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(encoding="utf-8")
    assert "_goal_completed(_exit, ctx.final_answer, ctx)" in src
