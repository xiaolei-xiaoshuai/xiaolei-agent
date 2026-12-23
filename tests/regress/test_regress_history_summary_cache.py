"""回归守卫: 历史摘要不得"每步重算" (2026-10-21).

## 现场（`probe_caller.log` 11:34:28.473 → 11:34:36.502，正好 8.01s）

子代理从第 9 步起，**每次 LLM 调用之前**都会把同一批旧消息重新摘要一遍：

```
react_core.py:1985  (_conv_history 超 16 条 → _old = hist[:-16])
  → react_core.py:2985  _summarize_history(_old)
      → llm_backend.simple_chat(..., timeout=8.0)   ← 写死 8s
```

而 Agnes 实测中位延迟 ≈ **14s** → 这个调用 **必然超时**，于是：

- 每步白烧 **8s**（600s 预算里 ~1/4 就这么没了）；
- 每步白烧 **一次请求**（429 放大器）；
- 拿回的永远只是降级文本（`"\n".join(lines[:8])`）。

同时 `history_token_budget` 固定 6000（截断线 12000 token）与 400K 窗口严重不匹配。

## 修法

- `_cached_history_summary(ctx, old, summarize)`：按"旧消息条数"缓存，攒够
  `_HIST_SUMMARY_REFRESH_EVERY`（6 条 ≈ 3 步）才重算；
- `_summarize_history` 的 LLM 超时 8s → 30s（比 provider 中位延迟长，才有意义）；
- `history_token_budget` 缺省 = 窗口的 5%（下限 6000），与窗口同比例。
"""

import asyncio

from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _HIST_SUMMARY_REFRESH_EVERY,
    _cached_history_summary,
)


class _Counter:
    def __init__(self, text="摘要"):
        self.calls = 0
        self.text = text

    async def __call__(self, old_messages):
        self.calls += 1
        return self.text


def _hist(n):
    return [{"role": "user", "content": f"m{i}"} for i in range(n)]


def test_same_batch_summarized_once():
    """同一条数重复调用 → 只烧一次 LLM。"""
    ctx = SimpleNamespace()
    counter = _Counter()
    for _ in range(5):
        assert asyncio.run(_cached_history_summary(ctx, _hist(20), counter)) == "摘要"
    assert counter.calls == 1


def test_recomputes_only_after_enough_growth():
    ctx = SimpleNamespace()
    counter = _Counter()
    asyncio.run(_cached_history_summary(ctx, _hist(20), counter))
    # 增长不足阈值 → 复用缓存
    asyncio.run(_cached_history_summary(ctx, _hist(20 + _HIST_SUMMARY_REFRESH_EVERY - 1), counter))
    assert counter.calls == 1
    # 攒够阈值 → 重算一次
    asyncio.run(_cached_history_summary(ctx, _hist(20 + _HIST_SUMMARY_REFRESH_EVERY), counter))
    assert counter.calls == 2


def test_cache_is_isolated_per_ctx():
    """两个子代理各算各的，不串味。"""
    ctx_a, ctx_b = SimpleNamespace(), SimpleNamespace()
    ca, cb = _Counter("A"), _Counter("B")
    assert asyncio.run(_cached_history_summary(ctx_a, _hist(20), ca)) == "A"
    assert asyncio.run(_cached_history_summary(ctx_b, _hist(20), cb)) == "B"
    assert (ca.calls, cb.calls) == (1, 1)


def test_empty_summary_cached_too():
    """LLM 失败返回空串也要缓存，否则失败会变成每步重试。"""
    ctx = SimpleNamespace()
    counter = _Counter("")
    for _ in range(3):
        assert asyncio.run(_cached_history_summary(ctx, _hist(20), counter)) == ""
    assert counter.calls == 1


class TestHistoryBudgetScales:
    def test_default_scales_with_window(self, monkeypatch):
        from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
        mgr = ContextBudgetManager(window_token_budget=400_000)
        assert mgr.history_token_budget == 20_000

    def test_small_window_has_floor(self):
        from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
        mgr = ContextBudgetManager(window_token_budget=1000)
        assert mgr.history_token_budget == 6000

    def test_explicit_value_wins(self):
        from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
        mgr = ContextBudgetManager(window_token_budget=400_000, history_token_budget=9999)
        assert mgr.history_token_budget == 9999
