"""test_regress_spec_reconcile_no_ghost_required.py

Fix #3 (session 0fa9f012 根因③): spec-reconcile 规格对账门不得把「上一阶段产出 /
脚手架回填里的实体」当成本阶段任务书点名的硬缺项（ghost required item）。

根因：`run_react` 的 spec 来源原先是 `goal_anchor or strip_agent_scaffold(task_description)`。
goal_ankor 可能是外层循环拼的脚手架体（【阶段上下文】+【用户最新回复】+阶段回填块），
里头上一阶段产出的实体（如 task_queue.py）会被当成「任务书点名」硬缺项；
本阶段根本没碰 task_queue.py 也照样驳回 complete（宁缺勿误杀）。

修法：`_spec_source = strip_agent_scaffold(goal_anchor) if goal_anchor else ""`，
先把脚手架/回填块剥掉，只保留锚点里的真实任务需求；空锚点再退回 task_description。

守卫：strip_agent_scaffold 必须摘掉【阶段上下文】回填块与 📋 其他 Agent 已有成果块，
使其中的实体不再被契约门当成本节点要求。
"""

import pytest

from core.multi_agent_v2.agents.completion_contract import strip_agent_scaffold


@pytest.fixture
def ghost_anchor():
    """模拟外层循环拼进 goal_anchor 的脚手架体：含【阶段上下文】+上一阶段产出 task_queue.py。"""
    return (
        "用户要求：编写一个 CSV 汇总脚本并写出 report.md。\n\n"
        "【阶段上下文（系统提示词回填）】\n"
        "当前阶段：2 / 2\n"
        "已完成阶段：1\n"
        "上一阶段（第 1 阶段）产出：\n"
        "  写入文件：task_queue.py, summary.json\n"
        "  上一阶段最终答复（仅供参考，非你的任务）：已按阶段要求写入 task_queue.py\n"
        "  各任务结果（简览）：...\n"
        "【用户最新回复】\n"
        "请把 report.md 再检查一遍。\n"
    )


def test_strip_removes_stage_context_block(ghost_anchor):
    cleaned = strip_agent_scaffold(ghost_anchor)
    assert "【阶段上下文" not in cleaned
    assert "系统提示词回填" not in cleaned
    assert "当前阶段：2 / 2" not in cleaned


def test_strip_removes_ghost_entity_task_queue_py(ghost_anchor):
    """上一阶段产出的 task_queue.py 不得出现在被视为任务要求的清理后文本里。"""
    cleaned = strip_agent_scaffold(ghost_anchor)
    assert "task_queue.py" not in cleaned


def test_strip_keeps_real_task_requirement(ghost_anchor):
    """真实任务需求（report.md、CSV 汇总脚本）必须保留，不被误伤。"""
    cleaned = strip_agent_scaffold(ghost_anchor)
    assert "report.md" in cleaned
    assert "CSV 汇总脚本" in cleaned or "汇总脚本" in cleaned


def test_shared_bus_block_is_stripped():
    """📋 其他 Agent 已有成果（末尾无闭合标记，切到文末）必须被剥离。"""
    text = (
        "任务：写出 sort.py。\n\n"
        "📋 其他 Agent 已有成果:\n"
        "  └─ 上一个 notes 节点的 summary：使用说明（运行 `postfix_orch3_sort.py`）…\n"
        "  交付物已通过系统验证\n"
    )
    cleaned = strip_agent_scaffold(text)
    assert "📋 其他 Agent 已有成果" not in cleaned
    assert "postfix_orch3_sort.py" not in cleaned
    assert "任务：写出 sort.py" in cleaned
