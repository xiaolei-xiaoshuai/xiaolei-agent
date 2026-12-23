"""2026-12-13 守卫: 强制终止不得伪装成 waiting_for_user + 失败不算空转。

事故背景: agent 干到 90% 被 Stall Guard 强制收尾, 但收尾兜底/澄清中间件
把 final_answer 补成"需要您的确认"前缀, 外层 _is_waiting_handoff 仅凭
success=False + 前缀就判成 waiting_for_user, done 保持 False, 摘要显示
0/1 假象, 真因(idle_round_limit)被掩盖。

修复:
  1) waiting_source 为权威: 只有 user_clarification 才是真等待;
     forced_stop/system_error 等非用户来源不算等待。
  2) 即使 waiting_source 缺失, exit_reason ∈ 强制终止集合时也不算等待。
  3) Stall Guard: 失败重试/重复读不再清零本轮进展(失败≠空转)。
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, "/Volumes/应用及项目扩展/小雷版agent")

from core.multi_agent_v2.agents.loop_manager import (
    LoopManager,
    _is_waiting_handoff,
    _FORCED_STOP_REASONS,
)


class TestForcedStopNotWaitingUser:
    """_is_waiting_handoff: 强制终止/系统错误来源不得判成等待用户。"""

    def test_forced_stop_with_confirm_prefix_is_not_waiting(self):
        """forced_stop + "需要您的确认"前缀 → 不是等待（真因被伪装的场景）。"""
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"
        result = {
            "success": False,
            "answer": "需要您的确认：\n\n请继续",
            "waiting_source": "forced_stop",
            "exit_reason": "idle_round_limit",
        }
        assert _is_waiting_handoff(result) is False

    def test_system_error_with_confirm_prefix_is_not_waiting(self):
        result = {
            "success": False,
            "answer": "需要您的确认：\n\n请继续",
            "waiting_source": "system_error",
        }
        assert _is_waiting_handoff(result) is False

    def test_forced_stop_reason_without_source_is_not_waiting(self):
        """waiting_source 缺失但 exit_reason 属强制终止集合 → 不算等待。"""
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"
        result = {
            "success": False,
            "answer": "需要您的确认：\n\n请继续",
            "exit_reason": "idle_round_limit",
        }
        assert _is_waiting_handoff(result) is False

    def test_middleware_kill_plan_is_not_waiting(self):
        """2026-12-13 现场 40f145cc: middleware_kill_plan(plan_check 强杀)
        即使带确认前缀也不得判成 waiting_for_user —— 它是失败，不是等人。"""
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"
        result = {
            "success": False,
            "answer": "需要您的确认：\n\n请继续",
            "waiting_source": "forced_stop",
            "exit_reason": "middleware_kill_plan",
        }
        assert _is_waiting_handoff(result) is False

    def test_middleware_kill_reason_without_source_is_not_waiting(self):
        """waiting_source 缺失但 exit_reason=middleware_kill_* → 也不算等待。"""
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"
        for reason in ("middleware_kill_plan", "middleware_kill_llm", "middleware_kill_tool"):
            result = {
                "success": False,
                "answer": "需要您的确认：\n\n请继续",
                "exit_reason": reason,
            }
            assert _is_waiting_handoff(result) is False, reason

    def test_real_clarification_with_middleware_kill_still_waiting(self):
        """真·澄清(ClarificationMiddleware 置 user_clarification)即使 exit_reason
        被设成 middleware_kill_plan，仍必须是等待 —— 防止修复过头误杀真澄清。"""
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"
        result = {
            "success": False,
            "answer": "需要您的确认：\n\n请确认是否继续",
            "waiting_source": "user_clarification",
            "exit_reason": "middleware_kill_plan",
            "clarification_options": [{"label": "继续", "action": "yes"}],
        }
        assert _is_waiting_handoff(result) is True

    def test_user_clarification_still_waiting(self):
        """真·澄清中断仍必须判成等待（回归保护：别修过头）。"""
        result = {
            "success": False,
            "answer": "需要您的确认：\n\n请确认是否继续",
            "clarification_options": [{"label": "继续", "action": "yes"}],
            "waiting_source": "user_clarification",
        }
        assert _is_waiting_handoff(result) is True

    def test_old_prefix_fallback_when_no_source(self):
        """waiting_source 缺失且无强制终止 reason → 回退旧前缀判定（兼容）。"""
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"
        result = {"success": False, "answer": "需要您的确认：\n\n请确认", "exit_reason": None}
        assert _is_waiting_handoff(result) is True

    def test_rollback_switch_restores_old_behavior(self):
        """开关=0 回滚旧行为：forced_stop 也按前缀判成等待。"""
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "0"
        try:
            result = {
                "success": False,
                "answer": "需要您的确认：\n\n请继续",
                "waiting_source": "forced_stop",
            }
            assert _is_waiting_handoff(result) is True
        finally:
            os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"


class TestRunIterationForcedStop:
    """run_iteration: 强制终止时 exit_reason 如实暴露真因，而非 waiting_for_user。"""

    def test_forced_stop_result_exposes_real_exit_reason(self):
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"
        os.environ["XIAOLEI_LOOP_STUCK_MAX"] = "3"
        m = LoopManager("u1", "s1")
        m.start_loop(["任务A"], [], max_iterations=10)
        import asyncio
        out = asyncio.run(m.run_iteration(lambda desc: {
            "success": False,
            "answer": "需要您的确认：\n\n请继续",
            "waiting_source": "forced_stop",
            "exit_reason": "idle_round_limit",
        }))
        assert out["exit_reason"] == "idle_round_limit"
        assert out["waiting"] is False
        assert out["waiting_source"] == "forced_stop"

    def test_middleware_kill_plan_exposes_real_exit_reason(self):
        """现场 40f145cc 场景: middleware_kill_plan 不得显示 waiting_for_user。"""
        os.environ["XIAOLEI_LOOP_WAITING_SOURCE_STRICT"] = "1"
        os.environ["XIAOLEI_LOOP_STUCK_MAX"] = "3"
        m = LoopManager("u1", "s1")
        m.start_loop(["调研工作流设计并写报告"], [], max_iterations=10)
        import asyncio
        out = asyncio.run(m.run_iteration(lambda desc: {
            "success": False,
            "answer": "需要您的确认：\n\n请继续",
            "waiting_source": "forced_stop",
            "exit_reason": "middleware_kill_plan",
        }))
        assert out["exit_reason"] == "middleware_kill_plan"
        assert out["waiting"] is False
        assert out["waiting_source"] == "forced_stop"


if __name__ == "__main__":
    import traceback
    tests = [
        TestForcedStopNotWaitingUser().test_forced_stop_with_confirm_prefix_is_not_waiting,
        TestForcedStopNotWaitingUser().test_system_error_with_confirm_prefix_is_not_waiting,
        TestForcedStopNotWaitingUser().test_forced_stop_reason_without_source_is_not_waiting,
        TestForcedStopNotWaitingUser().test_middleware_kill_plan_is_not_waiting,
        TestForcedStopNotWaitingUser().test_middleware_kill_reason_without_source_is_not_waiting,
        TestForcedStopNotWaitingUser().test_real_clarification_with_middleware_kill_still_waiting,
        TestForcedStopNotWaitingUser().test_user_clarification_still_waiting,
        TestForcedStopNotWaitingUser().test_old_prefix_fallback_when_no_source,
        TestForcedStopNotWaitingUser().test_rollback_switch_restores_old_behavior,
        TestRunIterationForcedStop().test_forced_stop_result_exposes_real_exit_reason,
        TestRunIterationForcedStop().test_middleware_kill_plan_exposes_real_exit_reason,
    ]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
            failed += 1
    print(f"\n{passed} passed, {failed} failed, {len(tests)} total")
    sys.exit(1 if failed else 0)
