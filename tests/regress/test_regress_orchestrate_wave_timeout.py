# tests/regress/test_regress_orchestrate_wave_timeout.py
"""P0-2 回归守卫: 编排外层超时必须覆盖"排队波次"

## 事故 (2026-10-20, deerflow 真实 CLI 测试)

4 个子代理 / 2 个并发槽位 = **2 波**。子代理的超时时钟各自从拿到槽位才开始
走, 但外层 `asyncio.wait_for` 从**第一波起跑**就开始计时, 旧公式:

    _outer = _inner + _SUBAGENT_TIMEOUT_MARGIN      # 300 + 60 = 360

首波跑满 300s 后次波才起跑, 外层到 360s 就把整个编排掐死 —— 次波白跑,
首波已完成的成果也一起丢。

## 修法

    _outer = _inner × ceil(任务数 / 并发槽位) + MARGIN

`tool_handler._orchestrate_outer_timeout()` 是唯一实现 (可直接单测)。
配套: `_SUBAGENT_TIMEOUT` 默认 300→600 (分析类任务 300s 连一轮都跑不完),
executor 兜底绳 `orchestrate` 单独放宽到 `内层×4 + 2×MARGIN` (覆盖 4 波)。
"""
import inspect

from core.multi_agent_v2.agents.subagent import tool_handler
from core.multi_agent_v2.agents.subagent.spawn import (
    _SUBAGENT_TIMEOUT,
    _SUBAGENT_TIMEOUT_MARGIN,
)
from core.multi_agent_v2.agents.subagent.tool_handler import _orchestrate_outer_timeout


class TestWaveMath:
    def test_four_tasks_two_slots_is_two_waves(self):
        outer, waves = _orchestrate_outer_timeout(600, 4, 2)
        assert waves == 2
        assert outer == 600 * 2 + _SUBAGENT_TIMEOUT_MARGIN

    def test_single_wave_unchanged(self):
        outer, waves = _orchestrate_outer_timeout(600, 2, 2)
        assert waves == 1
        assert outer == 600 + _SUBAGENT_TIMEOUT_MARGIN

    def test_odd_task_count_rounds_up(self):
        assert _orchestrate_outer_timeout(600, 5, 2)[1] == 3

    def test_slots_clamped_to_hard_cap_5(self):
        # 并发写 99 也只按 5 算 → 8 任务 = 2 波
        assert _orchestrate_outer_timeout(600, 8, 99)[1] == 2

    def test_zero_or_negative_is_safe(self):
        assert _orchestrate_outer_timeout(600, 0, 2)[1] == 1
        assert _orchestrate_outer_timeout(600, 4, 0)[1] == 4

    def test_outer_never_shorter_than_single_task(self):
        for n in (1, 2, 3, 4, 8):
            outer, _ = _orchestrate_outer_timeout(600, n, 2)
            assert outer >= 600 + _SUBAGENT_TIMEOUT_MARGIN


class TestWiring:
    def test_handler_uses_helper(self):
        src = inspect.getsource(tool_handler._handle_orchestrate)
        assert "_orchestrate_outer_timeout(" in src, (
            "handler 必须用波次公式算外层超时, 不许回到 _inner + MARGIN")
        assert "_outer = _inner + _SUBAGENT_TIMEOUT_MARGIN" not in src, (
            "旧单波公式已废弃 — 会掐死第二波及之后的任务")

    def test_default_inner_timeout_raised_to_900(self):
        """2026-10-22 迁移 (原 600 → 900): mini4 实测分析型子代理 2 轮并行读完
        26 个文件就用掉 600s (每轮 1 次带 26 份正文的 LLM 调用, Agnes 侧 250~300s),
        第 3 轮(写文件)必然被掐死 → write_file 永远 0 次。语义只增不减:
        只要"够读+写+自检三轮", 不许退回 300/600。"""
        src = inspect.getsource(__import__(
            "core.multi_agent_v2.agents.subagent.spawn", fromlist=["x"]))
        assert 'XIAOLEI_SUBAGENT_TIMEOUT", "900"' in src, (
            "内层默认超时必须 ≥900s (600s 实测读得完但写不了)")
        assert _SUBAGENT_TIMEOUT >= 900

    def test_executor_guard_covers_multiple_waves(self):
        from core.multi_agent_v2.agents import tool_executor
        guard = tool_executor.TOOL_TIMEOUTS["orchestrate"]
        # 4 波 (8 任务 / 2 并发) 的 handler 外层 = 900*4 + 60 = 3660
        assert guard >= 900 * 4 + _SUBAGENT_TIMEOUT_MARGIN, (
            f"executor 兜底绳 {guard}s 盖不住 4 波编排 — 会先于 handler 掐断")

    def test_executor_guard_still_wider_than_task(self):
        from core.multi_agent_v2.agents import tool_executor
        assert (tool_executor.TOOL_TIMEOUTS["orchestrate"]
                > tool_executor.TOOL_TIMEOUTS["task"])
