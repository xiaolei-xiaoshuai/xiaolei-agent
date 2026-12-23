"""P1 goal-round 续轮耗尽 log 回归守卫（2026-11-25）。

修 bug 必须同 commit 提交回归测试。
本守卫覆盖 _goal_round_active 耗尽分支的 log 行为。
"""
import logging
import inspect
import pytest

from core.multi_agent_v2.agents.react_core import (
    _goal_round_active,
    _GOAL_ROUND_MAX_EXTENSION,
)


class TestGoalRoundExhaustionLog:
    """_goal_round_active 耗尽分支必须打 log（不许静默停）。"""

    def test_exhausted_returns_false(self, monkeypatch):
        """depth >= max_iterations + EXTENSION → False（不续轮）。"""
        class FakeCtx:
            interrupted = False
            final_answer = None
            max_iterations = 10
            react_depth = 10 + _GOAL_ROUND_MAX_EXTENSION + 1  # 超上限
            _deliverable_verified = False

        assert _goal_round_active(FakeCtx()) is False

    def test_within_extension_returns_true(self):
        """depth 在上限内 + 产出型 + 无交付物 → True（续轮活着）。"""
        class FakeCtx:
            interrupted = False
            final_answer = None
            max_iterations = 10
            react_depth = 10  # 刚耗尽基础轮次，在 extension 内
            _deliverable_verified = False

        # 需要 mock _p03_production_flag 和 _has_real_deliverable
        import core.multi_agent_v2.agents.react_core as rc
        orig_p03 = rc._p03_production_flag
        orig_deliverable = rc._has_real_deliverable
        orig_text = rc._text_answer_acceptable
        try:
            rc._p03_production_flag = lambda ctx: True
            rc._has_real_deliverable = lambda ctx: False
            rc._text_answer_acceptable = lambda ctx, text: False
            assert _goal_round_active(FakeCtx()) is True
        finally:
            rc._p03_production_flag = orig_p03
            rc._has_real_deliverable = orig_deliverable
            rc._text_answer_acceptable = orig_text

    def test_exhaustion_log_present_in_source(self):
        """源码结构守卫：耗尽分支必须有 logger.info（不许静默）。"""
        src = inspect.getsource(_goal_round_active)
        assert "logger.info" in src, "耗尽分支缺 log（静默停）"
        # log 文案必须含 "耗尽" 关键词（可 grep 到）
        assert "耗尽" in src

    def test_base_zero_no_log(self, caplog):
        """_base <= 0（未配置 max_iterations）不打耗尽 log（正常不续轮）。"""
        class FakeCtx:
            interrupted = False
            final_answer = None
            max_iterations = 0
            react_depth = 0
            _deliverable_verified = False

        with caplog.at_level(logging.DEBUG):
            assert _goal_round_active(FakeCtx()) is False
        # 正常退出（base=0）不应有耗尽 log
        exhaustion_logs = [r for r in caplog.records if "耗尽" in r.message]
        assert len(exhaustion_logs) == 0
