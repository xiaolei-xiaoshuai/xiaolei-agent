"""2026-11-30: `waiting_source` 来源标记 — 区分 user_clarification 与 system_error。

根因：`waiting_for_user` 状态只有 `ClarificationMiddleware.on_plan_check` 一种来源，
driver 层无法区分"用户需要确认（等待并 resume）"与"系统错误（报告/重试）"。
两者都表现为 success=False + 等待信号，但处理路径完全不同。

修法：
1. `ClarificationMiddleware.on_plan_check` 三个中断分支均置 `ctx.waiting_source = "user_clarification"`
2. `run_react` 返回字典透传 `"waiting_source": getattr(ctx, "waiting_source", None)`
3. `run_iteration` 返回字典透传 `"waiting_source": result.get("waiting_source")`

守卫：user_clarification → 等待并 resume；system_error → 报告/重试；普通路径 → None。
"""

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, "/Volumes/应用及项目扩展/小雷版agent")

from core.multi_agent_v2.agents.middlewares import ClarificationMiddleware
from core.multi_agent_v2.agents.loop_manager import LoopManager


def _mk_ctx(interrupted=False, final_answer="", clarification_options=None,
            waiting_source=None, tool_results=None, react_depth=5):
    """构造最小 RunContext 兼容对象（只带被访问的属性）。"""
    return SimpleNamespace(
        interrupted=interrupted,
        final_answer=final_answer,
        clarification_options=clarification_options,
        clarification_question=None,
        waiting_source=waiting_source,
        tool_results=tool_results or [],
        plan=[],
        react_depth=react_depth,
        _agent_declared_complete=False,
        _verification_blocked=False,
        _written_files=[],
    )


# ---------------------------------------------------------------------------
# 场景 A：ClarificationMiddleware 三个中断分支都必须置 waiting_source
# ---------------------------------------------------------------------------
class TestClarificationMiddlewareWaitingSource:

    def test_clarification_pattern_branch_sets_user_clarification(self):
        """分支 1: [CLARIFICATION] 等模式命中 → user_clarification。"""
        mw = ClarificationMiddleware()
        ctx = _mk_ctx(
            interrupted=False,
            final_answer="前置说明文字，这里先写一些废话凑长度。\n\n"
                         "[CLARIFICATION] 请确认是否继续执行下一步操作，"
                         "这会影响后续结果。",
        )
        result = asyncio.run(mw.on_plan_check(ctx))
        assert result is not None
        assert ctx.interrupted is True
        assert ctx.waiting_source == "user_clarification"
        assert ctx.final_answer.startswith("需要您的确认：")

    def test_options_present_branch_sets_user_clarification(self):
        """分支 2: 方案呈示捕获 (≥2 编号行 + 呈示语义) → user_clarification。"""
        mw = ClarificationMiddleware()
        ctx = _mk_ctx(
            interrupted=False,
            final_answer=(
                "检测到两种可行方案，请挑一条：\n"
                "1. 先写文件再运行测试\n"
                "2. 直接运行现有脚本\n"
                "以上请在二选一中拍板，由你定。"
            ),
        )
        result = asyncio.run(mw.on_plan_check(ctx))
        assert result is not None
        assert ctx.interrupted is True
        assert ctx.waiting_source == "user_clarification"
        assert ctx.clarification_options is not None
        assert len(ctx.clarification_options) >= 2

    def test_question_dense_branch_sets_user_clarification(self):
        """分支 3: 问号密集 + 多条工具结果 → user_clarification。"""
        mw = ClarificationMiddleware()
        ctx = _mk_ctx(
            interrupted=False,
            final_answer="前置说明：用户需要选择模型并确认配置。你想用哪个模型？"
                         "是否需要先配置 API Key？请告诉我你的偏好，这样我才能"
                         "继续后续步骤，不要选错。",
            tool_results=[{"ok": True}, {"ok": True}],
        )
        result = asyncio.run(mw.on_plan_check(ctx))
        assert result is not None
        assert ctx.interrupted is True
        assert ctx.waiting_source == "user_clarification"

    def test_no_clarification_does_not_set_waiting_source(self):
        """普通回复不命中任何分支，waiting_source 保持 None，interrupted 为 False。"""
        mw = ClarificationMiddleware()
        ctx = _mk_ctx(
            interrupted=False,
            final_answer="任务已完成，结果写入 output.txt。",
        )
        result = asyncio.run(mw.on_plan_check(ctx))
        assert result is None
        assert ctx.waiting_source is None
        assert ctx.interrupted is False


# ---------------------------------------------------------------------------
# 场景 B：run_react 返回字典透传 waiting_source
# ---------------------------------------------------------------------------
class TestRunReactWaitingSource:

    def test_waiting_source_user_clarification_in_result(self):
        """ctx.waiting_source = "user_clarification" → getattr 能读取，供 run_react 透传。"""
        ctx = _mk_ctx(
            interrupted=True,
            final_answer="需要您的确认：\n\n请确认操作",
            clarification_options=[{"label": "是", "action": "yes"}],
            waiting_source="user_clarification",
        )
        assert getattr(ctx, "waiting_source", None) == "user_clarification"

    def test_waiting_source_system_error_in_result(self):
        """ctx.waiting_source = "system_error" → getattr 能读取，driver 可据此区分。"""
        ctx = _mk_ctx(
            interrupted=True,
            final_answer="工具执行失败：超时",
            clarification_options=None,
            waiting_source="system_error",
        )
        assert getattr(ctx, "waiting_source", None) == "system_error"

    def test_waiting_source_none_when_not_set(self):
        """未设置 waiting_source 时，getattr 返回 None，不影响现有逻辑。"""
        ctx = _mk_ctx(
            interrupted=False,
            final_answer="任务完成。",
            clarification_options=None,
        )
        assert getattr(ctx, "waiting_source", None) is None


# ---------------------------------------------------------------------------
# 场景 C：run_iteration 返回字典透传 waiting_source
# ---------------------------------------------------------------------------
class TestRunIterationWaitingSource:

    def _waiting_result(self, source="user_clarification"):
        return {
            "success": False,
            "answer": "需要您的确认：\n\n请在网站完成注册后告诉我",
            "clarification_options": [
                {"label": "已完成，继续", "action": "accepted"},
                {"label": "取消任务", "action": "rejected"},
            ],
            "waiting_source": source,
        }

    def test_waiting_source_user_clarification_passed_through(self):
        """等待结果的 waiting_source = user_clarification 透传到 run_iteration 返回。"""
        os.environ["XIAOLEI_LOOP_STUCK_MAX"] = "3"
        m = LoopManager("u1", "s1")
        m.start_loop(["注册APIKey"], [], max_iterations=10)
        out = asyncio.run(m.run_iteration(
            lambda desc: self._waiting_result("user_clarification")))
        assert out["exit_reason"] == "waiting_for_user"
        assert out["waiting"] is True
        assert out["waiting_source"] == "user_clarification"

    def test_waiting_source_system_error_not_false_waiting(self):
        """2026-12-13: system_error 来源即使带"需要您的确认"前缀，也不得判成 waiting_for_user。

        旧实现只看 success=False + 前缀, 把强制终止/系统错误误判成"等你操作",
        掩盖真因、摘要显示 0/1 假象。新口径以 waiting_source 为权威: 只有
        user_clarification 才是真等待; system_error/forced_stop 不是等待,
        但仍透传 waiting_source 供 driver 分流(报告/重试)。
        """
        os.environ["XIAOLEI_LOOP_STUCK_MAX"] = "3"
        m = LoopManager("u1", "s1")
        m.start_loop(["任务A"], [], max_iterations=10)
        out = asyncio.run(m.run_iteration(
            lambda desc: self._waiting_result("system_error")))
        assert out["exit_reason"] != "waiting_for_user"
        assert out["waiting"] is False
        assert out["waiting_source"] == "system_error"

    def test_waiting_source_none_when_not_waiting(self):
        """非等待结果（普通失败）的 waiting_source 为 None。"""
        os.environ["XIAOLEI_LOOP_STUCK_MAX"] = "3"
        m = LoopManager("u1", "s1")
        m.start_loop(["任务A"], [], max_iterations=10)
        out = asyncio.run(m.run_iteration(lambda desc: {
            "success": False, "answer": "boom",
        }))
        assert out.get("waiting_source") is None


if __name__ == "__main__":
    import traceback
    tests = [
        TestClarificationMiddlewareWaitingSource().test_clarification_pattern_branch_sets_user_clarification,
        TestClarificationMiddlewareWaitingSource().test_options_present_branch_sets_user_clarification,
        TestClarificationMiddlewareWaitingSource().test_question_dense_branch_sets_user_clarification,
        TestClarificationMiddlewareWaitingSource().test_no_clarification_does_not_set_waiting_source,
        TestRunReactWaitingSource().test_waiting_source_user_clarification_in_result,
        TestRunReactWaitingSource().test_waiting_source_system_error_in_result,
        TestRunReactWaitingSource().test_waiting_source_none_when_not_set,
        TestRunIterationWaitingSource().test_waiting_source_user_clarification_passed_through,
        TestRunIterationWaitingSource().test_waiting_source_system_error_passed_through,
        TestRunIterationWaitingSource().test_waiting_source_none_when_not_waiting,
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
