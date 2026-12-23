"""回归守卫: 进度未满的「口头完成」不得盖 ✅ (2026-12-17 oil-pipe session 9c50ab1e)

事故: agent 对「打开前后端 + 修登录」只写了检查报告, todo 停在 0/4, 却以
exit=completed_with_answer 收尾。_goal_completed 无条件 True → turn_summary
把 4 个任务全标 ✅ 已完成 + 注入「已完成项禁止重做」→ 下一轮 agent 一看
前置全做完了, 就只回顾+承诺再收工。用户每催一次, 这个循环跑一次。

修法:
  ① _goal_completed 对 completed_with_answer / agent_declared_complete
     必须看 active_todos, 有 pending → 判未完成（落断点 / 可续接 / 标 ❌）;
  ② turn_summary._segment_done 渲染 ✅ 时也以 todo 为准,
     连已落盘的历史脏数据一起纠正, 不必重写 json。
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import turn_summary as ts
from core.multi_agent_v2.agents.react_core import _goal_completed


def _pending_todos(n_done=0, n_pending=4):
    todos = []
    for i in range(n_done):
        todos.append({"content": f"done {i}", "status": "completed"})
    for i in range(n_pending):
        todos.append({"content": f"open port {9200 + i}", "status": "pending"})
    return todos


class _Ctx:
    """最小 ctx：只带 _goal_completed 在本分支需要的字段。"""

    def __init__(self, todos, plan_only_mode=False):
        self.active_todos = todos
        self.plan_only_mode = plan_only_mode


# ── turn_summary 渲染层 ────────────────────────────────────────────────

def test_segment_done_false_when_pending_todos():
    """completed=True 但 0/4 todo → 真未完成。"""
    seg = {"completed": True, "exit_reason": "completed_with_answer",
           "todos": _pending_todos()}
    assert ts._segment_done(seg) is False


def test_segment_done_true_when_all_todos_done():
    seg = {"completed": True, "exit_reason": "completed_with_answer",
           "todos": _pending_todos(n_done=4, n_pending=0)}
    assert ts._segment_done(seg) is True


def test_segment_done_true_when_no_todos():
    """纯问答任务无 todo → 信原 completed 标记。"""
    assert ts._segment_done({"completed": True, "todos": []}) is True


def test_render_segment_shows_incomplete_not_checkmark():
    """便签正文必须渲染 ❌ 未完成, 不能是 ✅。"""
    lines = ts._render_segment({
        "task": "打开前后端所有端口",
        "completed": True,
        "exit_reason": "completed_with_answer",
        "summary": "已完成核查, 下一步继续推进",
        "todos": _pending_todos(),
    })
    body = "\n".join(lines)
    assert "❌ 未完成" in body
    assert "✅ 已完成" not in body
    assert "进度: 0/4" in body


# ── 完成判定源头 ────────────────────────────────────────────────────────

def test_goal_completed_false_for_completed_with_answer_with_pending_todos():
    ctx = _Ctx(_pending_todos())
    assert _goal_completed("completed_with_answer", "已完成核查, 下一步继续", ctx) is False


def test_goal_completed_false_for_agent_declared_complete_with_pending_todos():
    ctx = _Ctx(_pending_todos())
    assert _goal_completed("agent_declared_complete", "已完成核查", ctx) is False


def test_goal_completed_true_when_todos_done():
    ctx = _Ctx(_pending_todos(n_done=4, n_pending=0))
    assert _goal_completed("completed_with_answer", "done", ctx) is True


def test_goal_completed_true_when_no_todos():
    """纯问答(无 todo) 仍算完成, 避免误伤。"""
    ctx = _Ctx([])
    assert _goal_completed("completed_with_answer", "答案", ctx) is True


def test_goal_completed_plan_mode_ignores_todos():
    """规划模式的 todo 是计划清单, 不据此判未完成。"""
    ctx = _Ctx(_pending_todos(), plan_only_mode=True)
    assert _goal_completed("completed_with_answer", "plan done", ctx) is True


def test_deliverable_complete_unaffected():
    """有实物的 deliverable_complete 不受影响。"""
    ctx = _Ctx(_pending_todos())
    assert _goal_completed("deliverable_complete", "done", ctx) is True
