"""2026-11-30: `waiting_for_user` 是非终态，完成门不得拦截或清空。

根因：`ClarificationMiddleware.on_plan_check` 置 `ctx.interrupted=True` +
`ctx.final_answer="需要您的确认：…"` + `ctx.clarification_options=[...]`，
返回 `jump_to="end"`；内层步骤循环break后，`_postcondition_gate` 仍按完成门
运行，`_postcondition_gate_inner` 把 `ctx.final_answer` 清成 ""（行 4351/4381），
导致 `_is_waiting_handoff` 无法识别，外层循环把等待误判为 task 失败。

修法：
1. `_postcondition_gate` 顶部加 `_is_waiting_state` 守卫，命中时直接返回
   `(False, "waiting_for_user_preserved")`，不再运行任一完成门；
2. `_postcondition_gate_inner` 两处 `ctx.final_answer = ""` 加 `not _is_waiting_state(ctx)`
   守卫（深度防御）；
3. 轮末 `completed_with_answer` 覆写分支加 `not _is_waiting_state(ctx)` 守卫，
   防止把 exit_reason 改写为 "completed_with_answer"。
"""
from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _is_waiting_state,
    _postcondition_gate,
    _postcondition_gate_inner,
)


def _mk_ctx(interrupted=False, final_answer="", clarification_options=None, plan=None,
            react_depth=5):
    """构造最小 RunContext 兼容对象（只带被访问的属性）。"""
    return SimpleNamespace(
        interrupted=interrupted,
        final_answer=final_answer,
        clarification_options=clarification_options,
        plan=plan or [],
        react_depth=react_depth,
        tool_results=[],
        _agent_declared_complete=False,
        _verification_blocked=False,
        _written_files=[],
    )


class TestIsWaitingState:
    def test_interrupted_plus_options_is_waiting(self):
        ctx = _mk_ctx(interrupted=True,
                      final_answer="需要您的确认：\n\n请确认",
                      clarification_options=[{"label": "是", "action": "yes"}])
        assert _is_waiting_state(ctx) is True

    def test_interrupted_plus_prefix_is_waiting(self):
        ctx = _mk_ctx(interrupted=True,
                      final_answer="需要您的确认：\n\n请输入验证码",
                      clarification_options=None)
        assert _is_waiting_state(ctx) is True

    def test_not_interrupted_not_waiting(self):
        ctx = _mk_ctx(interrupted=False,
                      final_answer="需要您的确认：\n\n某事")
        assert _is_waiting_state(ctx) is False

    def test_interrupted_but_plain_failure_not_waiting(self):
        ctx = _mk_ctx(interrupted=True,
                      final_answer="执行失败：boom",
                      clarification_options=None)
        assert _is_waiting_state(ctx) is False

    def test_interrupted_empty_answer_not_waiting(self):
        ctx = _mk_ctx(interrupted=True, final_answer="", clarification_options=None)
        assert _is_waiting_state(ctx) is False


class TestPostconditionGatePreservesWaiting:
    def test_gate_returns_preserved_when_waiting(self):
        """等待态下 `_postcondition_gate` 直接返回，不清 final_answer。"""
        ctx = _mk_ctx(interrupted=True,
                      final_answer="需要您的确认：\n\n请确认操作",
                      clarification_options=[{"label": "是", "action": "yes"}])
        should_continue, reason = _postcondition_gate(ctx)
        assert should_continue is False
        assert reason == "waiting_for_user_preserved"
        # final_answer 必须保留，不能被清成 ""
        assert ctx.final_answer == "需要您的确认：\n\n请确认操作"

    def test_gate_preserves_prefix_only_waiting(self):
        """只有正文前缀（无 options）的等待态也必须保留。"""
        ctx = _mk_ctx(interrupted=True,
                      final_answer="需要您的确认：\n\n请输入邮箱验证码",
                      clarification_options=None)
        should_continue, reason = _postcondition_gate(ctx)
        assert should_continue is False
        assert reason == "waiting_for_user_preserved"
        assert ctx.final_answer.startswith("需要您的确认")

    def test_gate_normal_path_unaffected(self):
        """非等待态下 `_postcondition_gate` 行为不变（plan 为空、无 final_answer）。"""
        ctx = _mk_ctx(interrupted=False, final_answer="", clarification_options=None,
                      react_depth=1)
        should_continue, reason = _postcondition_gate(ctx)
        assert should_continue is False
        assert reason == ""

    def test_gate_inner_does_not_clear_during_waiting(self):
        """`_postcondition_gate_inner` 两处 `final_answer = ""` 遇等待态不执行。"""
        ctx = _mk_ctx(interrupted=True,
                      final_answer="需要您的确认：\n\n请确认",
                      clarification_options=[{"label": "x", "action": "y"}],
                      plan=[])
        # plan 为空 → 路3（无 plan 路径），_agent_declared_complete 为 False → 返回 (False, "")
        # 但即使走到 plan 非空的分支，也不应清 final_answer
        should_continue, reason = _postcondition_gate_inner(ctx)
        assert ctx.final_answer == "需要您的确认：\n\n请确认"


class TestPostconditionGateNormalOperation:
    """守卫：非等待态下，完成门照常工作，不误伤。"""

    def test_plan_incomplete_clears_final_answer(self):
        """计划未完成且后置条件未满足时，非等待态应清 final_answer（原有行为保留）。"""
        from core.multi_agent_v2.agents.middleware import PlanStep
        plan = [PlanStep(index=0, description="步骤1", status="pending",
                         tool_names=["write_file"],
                         postconditions=["file_exists:/tmp/nonexistent_xyz_12345"])]
        ctx = _mk_ctx(interrupted=False,
                      final_answer="我想完成了",
                      clarification_options=None,
                      plan=plan,
                      react_depth=5)
        should_continue, reason = _postcondition_gate(ctx)
        assert should_continue is True
        assert reason == "plan_incomplete"
        assert ctx.final_answer == ""

    def test_not_interrupted_still_runs_gates(self):
        """interrupted=False 时，即使 final_answer 有「需要您的确认」前缀，
        也不触发等待守卫（守卫同时要求 interrupted=True）。"""
        ctx = _mk_ctx(interrupted=False,
                      final_answer="需要您的确认：\n\n某事",
                      clarification_options=None,
                      react_depth=1)
        should_continue, reason = _postcondition_gate(ctx)
        # 非等待态，应正常走完成门逻辑（plan 为空 → 返回 (False, "")）
        assert should_continue is False
