"""P1 回归守卫: 上下文窗口 85% 触发 + 滑窗裁剪优先 (0 LLM)

根因 (2026-10-05):
- 旧逻辑 CompactionMiddleware 每轮跑 async_check_and_compact, 触发线是
  total_chars > 6000 (≈1700 token, 过早), 一触发就 LLM 摘要 → 惊群源头
- 用户诉求: 改 opencode 按需思想 — 上下文窗口用到 85% 才动手, 先 0-LLM 滑窗
  裁剪 (丢最旧 tool_results, 保留最近 16 轮), 裁完仍超 85% 才升级 LLM 摘要

修后契约 (本守卫锁死):
1. <85% 窗口: async_check_and_compact 返回 False, 0 压缩 0 LLM
2. 85% 触发 + 滑窗裁剪够 (tool_results 多): 丢最旧后降到 85% 以下 → 0 LLM 成功
3. 85% 触发 + 裁剪不够 (全是高价值大结果): 升级 LLM 摘要 (mock router.chat)
4. L3 / ContextCompactor 默认 compact_threshold = 0.85 (不再是 0.7)
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
from core.multi_agent_v2.agents.middleware import RunContext


def _make_ctx():
    ctx = RunContext(task_description="t")
    ctx.tool_results = []
    ctx._conversation_history = []
    ctx.knowledge_context = ""
    ctx.plan = []
    ctx.final_answer = ""
    ctx.last_error = ""
    ctx.react_depth = 0
    return ctx


def _big_entry(i: int, chars: int = 2000) -> dict:
    """一条 tool_result, result 约 chars 字符 (≈ chars/3.5 tokens)。"""
    return {
        "tool_call": {"name": "read_file", "arguments": {"path": f"f{i}"}},
        "result": "x" * chars,
        "success": True,
    }


class TestNoTriggerUnder85:
    def test_below_85pct_no_compaction(self):
        """窗口 85% 以下 + chars 不溢出 → 返回 False, 0 压缩 0 LLM。

        双口径 (85% token OR chars 溢出) 都未达才不压缩。这里把 max_context_chars
        拉满让 chars 口径不触发, 隔离 85% token 语义。
        """
        b = ContextBudgetManager(
            window_token_budget=12000, compact_trigger_ratio=0.85,
            max_context_chars=999999, safety_margin=0,
            sliding_window_turns=16)
        ctx = _make_ctx()
        # 8 条 × 2000 字符 ≈ 5700 tokens < 10200 (12000*0.85), chars 不溢出
        for i in range(8):
            ctx.tool_results.append(_big_entry(i))
            ctx._conversation_history.append({"role": "user", "content": "hi"})
        assert b._over_compact_trigger(ctx) is False
        out = asyncio.run(b.async_check_and_compact(ctx))
        assert out is False
        # 0 压缩: tool_results 原样保留
        assert len(ctx.tool_results) == 8

    def test_85pct_is_token_not_message_count(self):
        """85% 按 token (窗口预算), 不是消息条数。2000 字符/条 ≈ 571 token。

        双口径: token 超 85% 触发, 即便 chars 没溢出 (max_context_chars 拉满)。
        """
        b = ContextBudgetManager(
            window_token_budget=12000, compact_trigger_ratio=0.85,
            max_context_chars=999999, safety_margin=0,
            sliding_window_turns=16)
        ctx = _make_ctx()
        # 18 条 × 2000 字符 ≈ 10285 tokens > 10200 (85% 线), chars 不溢出
        for i in range(18):
            ctx.tool_results.append(_big_entry(i))
        assert b._over_compact_trigger(ctx) is True


class TestSlidingWindowPruneWins:
    def test_prune_runs_after_summary(self):
        """2026-10-10 先摘要再裁剪 (用户拍板, 翻转 P1 旧顺序):
        85% 触发后, 先摘要旧条目 (0 轮/可摘要条目=0 时降级) + 滑窗裁剪收尾,
        不再"裁剪够就 0 摘要"。本用例 20 条: 摘要后裁剪收尾, tool_results 仍收敛。
        旧契约 (test_prune_avoids_llm_when_enough) 已按新顺序迁移。
        """
        b = ContextBudgetManager(
            window_token_budget=12000, compact_trigger_ratio=0.85,
            max_context_chars=999999, safety_margin=0,
            sliding_window_turns=16, use_llm_compaction=True)
        ctx = _make_ctx()
        for i in range(20):
            ctx.tool_results.append(_big_entry(i))
            ctx._conversation_history.append({"role": "user", "content": "hi"})
        with patch("core.multi_agent_v2.agents.context_budget.ContextBudgetManager._llm_summarize") as m:
            m.return_value = AsyncMock()
            out = asyncio.run(b.async_check_and_compact(ctx))
            assert out is True
            # 新顺序: 先摘要 (LLM 被调 1 次) 再裁剪收尾
            m.assert_awaited(), "先摘要再裁剪: 摘要 (LLM) 应先执行"
        # 裁剪收尾: tool_results 仍收敛到 ≤ 摘要占位 + 最近 16 轮
        assert len(ctx.tool_results) <= 17


class TestLLMFallbackWhenPruneInsufficient:
    def test_llm_summarize_when_prune_not_enough(self):
        """2026-10-10 先摘要再裁剪: 摘要 (LLM) 先行, 裁剪收尾。
        本用例 6 条: 摘要后裁剪, _llm_summarize 必被调 (摘要先行)。
        旧 docstring 描述"滑窗先白嫖裁到 4 再 LLM"已按新顺序迁移。
        """
        b = ContextBudgetManager(
            window_token_budget=2000, compact_trigger_ratio=0.85,
            sliding_window_turns=4, protected_recent_turns=2,
            use_llm_compaction=True)
        ctx = _make_ctx()
        for i in range(6):
            ctx.tool_results.append(_big_entry(i, chars=4000))
            ctx._conversation_history.append({"role": "user", "content": "hi"})
        with patch("core.multi_agent_v2.agents.context_budget.ContextBudgetManager._llm_summarize") as m:
            m.return_value = AsyncMock(return_value="SUMMARY")
            out = asyncio.run(b.async_check_and_compact(ctx))
            assert out is True
            m.assert_awaited(), "先摘要再裁剪: LLM 摘要应先执行 (裁剪收尾)"


class TestL3ThresholdBump:
    def test_l3_default_threshold_is_85(self):
        """L3LLMCompaction 默认 compact_threshold 0.7 → 0.85 (P1 对齐)。"""
        from core.memory.l3_llm_compaction import L3LLMCompaction
        l3 = L3LLMCompaction(model_limit=10000)
        # 8500 tokens 触发 (0.85*10000=8500 上限, >8500 才 True)
        assert l3.should_compact(9000) is True
        assert l3.should_compact(8000) is False

    def test_context_compactor_default_threshold_is_85(self):
        """ContextCompactor 默认 compact_threshold 0.7 → 0.85。"""
        from core.memory.context_compactor import ContextCompactor
        c = ContextCompactor(model_limit=10000)
        assert c.compact_threshold == 0.85
