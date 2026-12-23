"""回归守卫: 子代理墙钟预算用到 75% 必须强推"先写交付物" (2026-10-21).

## 现场

e2e4 / e2e5 / e2e6 连续三场端到端，分析型子代理都在**读得很欢**，到 600s 被
hard-timeout 掐死时 `write_file` 仍是 **0 次** —— 主代理拿到的"部分结果"里没有任何
文件可汇总，用户侧就是"报告永远产不出来"。

## 修法

`run_react(..., max_wall_seconds=...)` 记录起点与预算；每轮开始时
`_budget_wrapup_nudge(ctx)` 检查：

- 非子代理 / 没预算 / 已推过 → 不触发；
- 已用 ≥ `_SUBAGENT_WRAPUP_RATIO`（2026-10-22 由 0.75 提前到 0.6，
  mini4 实测 0.75×600s 只剩 150s，不够一次带 26 份正文的 LLM 往返）→ 返回一句强指令："立刻 write_file 写交付物，
  不要再读新文件"，同一 ctx 只推一次（否则会变成每轮刷屏）。

spawn 侧把 `_inner_timeout` 作为 `max_wall_seconds` 传进来，预算与超时同一来源。
"""

import time
from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _SUBAGENT_WRAPUP_RATIO,
    _budget_wrapup_nudge,
)


def _ctx(budget=600, elapsed=0, is_sub=True):
    return SimpleNamespace(
        _is_subagent=is_sub,
        _wall_budget_s=budget,
        _react_started_at=time.time() - elapsed,
    )


def test_before_threshold_does_nothing():
    ctx = _ctx(budget=600, elapsed=600 * _SUBAGENT_WRAPUP_RATIO - 30)
    assert _budget_wrapup_nudge(ctx) is None


def test_at_threshold_nudges_to_write_deliverable():
    ctx = _ctx(budget=600, elapsed=600 * _SUBAGENT_WRAPUP_RATIO + 1)
    hint = _budget_wrapup_nudge(ctx)
    assert hint and "write_file" in hint
    assert "不要再读新文件" in hint
    assert "75%" in hint or "%" in hint


def test_only_once_per_ctx():
    ctx = _ctx(budget=600, elapsed=590)
    assert _budget_wrapup_nudge(ctx) is not None
    assert _budget_wrapup_nudge(ctx) is None, "同一 ctx 只推一次，否则每轮刷屏"


def test_main_agent_not_affected():
    ctx = _ctx(budget=600, elapsed=599, is_sub=False)
    assert _budget_wrapup_nudge(ctx) is None


def test_missing_budget_or_start_no_crash():
    assert _budget_wrapup_nudge(SimpleNamespace(_is_subagent=True)) is None
    assert _budget_wrapup_nudge(
        SimpleNamespace(_is_subagent=True, _wall_budget_s=None,
                        _react_started_at=time.time())) is None
    assert _budget_wrapup_nudge(
        SimpleNamespace(_is_subagent=True, _wall_budget_s=600,
                        _react_started_at=None)) is None


def test_zero_budget_no_crash():
    ctx = _ctx(budget=0, elapsed=100)
    assert _budget_wrapup_nudge(ctx) is None


def test_custom_now_for_deterministic_testing():
    # 2026-10-22 阈值 0.75 → 0.6 迁移: 55% 不推 / 65% 推
    ctx = SimpleNamespace(_is_subagent=True, _wall_budget_s=100, _react_started_at=1000.0)
    assert _budget_wrapup_nudge(ctx, now=1055.0) is None
    assert _budget_wrapup_nudge(ctx, now=1065.0) is not None
