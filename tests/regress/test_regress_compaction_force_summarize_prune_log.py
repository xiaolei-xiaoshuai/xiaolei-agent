# tests/regress/test_regress_compaction_force_summarize_prune_log.py
"""回归: "先摘要再裁剪"压缩路径真实日志 + 翻日志指针 (2026-10-11 逼压缩验)。

根因/背景 (用户 2026-10-11 "重点看先摘要再裁剪功能本身, 不是降级"):
  需验证压缩顺序翻转 (6a05af0) 在真实 ContextBudgetManager 代码路径下:
  1. 触发 85% 窗口后, "先摘要再裁剪" 日志行真实出现 (非降级模板兜底误判)
  2. 摘要条目含 "翻日志" 指针 (search_history / conversation_ledger) — 裁了翻得回
  3. 滑窗裁剪收尾: 旧条目被摘要接管, 保留最近 sliding_window_turns 轮

守卫目标 (hermetic: 真 ContextBudgetManager + 假 RunContext, mock LLM 路由不可用
→ 走模板摘要降级, 但仍验"先摘要后裁剪"顺序 + 翻日志指针真实生成):
  - P1 压缩触发日志行 "P1 压缩触发" 真实打点
  - "先摘要再裁剪" 日志行真实打点 (区别于纯裁剪的 "无可摘要旧条目, 滑窗裁剪收尾")
  - 摘要占位条目 result 含 search_history 指针
  - 裁剪后 tool_results 收敛到 sliding_window_turns
"""
import asyncio
import logging

import pytest

from core.multi_agent_v2.agents.context_budget import ContextBudgetManager


class _FakeCtx:
    def __init__(self):
        self.tool_results = [
            {"tool_call": {"name": "read_file", "arguments": {"path": f"/x/f{i}.py"}},
             "success": True, "result": {"data": "x" * 5000}}
            for i in range(20)
        ]
        self._conversation_history = []
        self.task_description = "分析核心模块"
        self.knowledge_context = ""
        self.forced_instructions = ""
        self.last_error = ""
        self.react_depth = 8
        self.session_id = "s_test"
        self._session_id = "s_test"
        self.active_todos = None
        self._pending_messages = []
        self._is_subagent = False

    def __getattr__(self, name):
        return ""


@pytest.fixture()
def budget(monkeypatch):
    import core.engine.llm_backend as lbe

    class _NoRouter:
        def is_available(self):
            return False

    monkeypatch.setattr(lbe, "get_llm_router", lambda: _NoRouter())
    mgr = ContextBudgetManager(
        max_context_chars=100,
        safety_margin=0,
        window_token_budget=12000,
        compact_trigger_ratio=0.85,
        sliding_window_turns=16,
        protected_recent_turns=2,
        min_rounds_before_compact=3,
        use_llm_compaction=True,
        use_v1_compaction=False,
    )
    # 强制触发线 (不依赖真实 token 估算, 确定性触发)
    mgr._over_compact_trigger = lambda c: True
    mgr._estimate_total_tokens = lambda c: 100000
    return mgr


def test_force_compaction_logs_summarize_before_prune(budget, caplog):
    """1) 触发 85% → '先摘要再裁剪' 日志行真实出现 (功能本身, 非纯裁剪)。"""
    ctx = _FakeCtx()
    with caplog.at_level(logging.INFO, logger="core.multi_agent_v2.agents.context_budget"):
        did = asyncio.run(budget.async_check_and_compact(ctx))
    assert did is True
    joined = "\n".join(r.message for r in caplog.records)
    assert "P1 压缩触发" in joined, f"缺 P1 压缩触发日志: {joined[:300]}"
    assert "先摘要再裁剪" in joined, (
        f"未出现 '先摘要再裁剪' 功能日志 (可能走了纯裁剪降级路径): {joined[:400]}"
    )
    # 不是 "无可摘要旧条目, 滑窗裁剪收尾" 那条降级路径
    assert "无可摘要旧条目, 滑窗裁剪收尾" not in joined


def test_pruned_entries_carry_ledger_pointer(budget):
    """2) 被摘要接管的旧条目 result 含翻日志指针 (search_history)。"""
    ctx = _FakeCtx()
    asyncio.run(budget.async_check_and_compact(ctx))
    _pointer_entries = [
        e for e in ctx.tool_results if "search_history" in str(e.get("result", ""))
    ]
    assert _pointer_entries, "无条目携带 search_history 翻日志指针 — 裁了翻不回"


def test_prune_converges_to_sliding_window(budget):
    """3) 裁剪后 tool_results 收敛到 sliding_window_turns 附近。"""
    ctx = _FakeCtx()
    _before = len(ctx.tool_results)
    assert _before == 20
    asyncio.run(budget.async_check_and_compact(ctx))
    # 滑窗保留最近 16 轮, 摘要接管后总数应远小于 20
    assert len(ctx.tool_results) <= 16, (
        f"裁剪未收敛: {len(ctx.tool_results)} 仍 > sliding_window_turns"
    )


def test_replay_instruction_injected(budget):
    """4) 压缩后 forced_instructions 注入重放指令 (LLM 凭摘要继续)。"""
    ctx = _FakeCtx()
    assert ctx.forced_instructions == ""
    asyncio.run(budget.async_check_and_compact(ctx))
    assert "上下文已压缩" in ctx.forced_instructions, "重放指令未注入"
