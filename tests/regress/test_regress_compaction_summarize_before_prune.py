# tests/regress/test_regress_compaction_summarize_before_prune.py
"""回归: 压缩顺序 — 先摘要旧条目, 再滑窗裁剪 (用户拍板, 2026-10-10)。

根因: 旧顺序"先滑窗裁剪(丢最旧16轮, 0 LLM) → 裁完还满才升级 LLM 摘要"导致
"不摘要就裁剪, 旧条目原文没了, 后面要翻就翻不回"。修法: 先对旧条目生成
结构化摘要(带 search_history 翻日志指针), 摘要完成后才滑窗裁剪收尾; 裁掉的
细节仍在 conversation_ledger 全量账本, 可翻回。

守卫目标 (hermetic: ContextBudgetManager + 假 RunContext, mock LLM 路由):
  1) 正常路径: generate_compaction_summary (摘要) 调用发生在 _sliding_window_prune 之前
  2) 无可摘要旧条目 (compact_count=0): 降级只做滑窗裁剪, 不调摘要
  3) 摘要模板含"翻日志"指针 (search_history / conversation_ledger 字样)
  4) LLM 摘要失败 (router 不可用): 降级模板摘要, 裁剪仍执行, 不死锁
  5) 摘要后 _rebuild_after_compaction 被调用 (旧条目被摘要占位接管)
"""
import asyncio

import pytest

from core.multi_agent_v2.agents.context_budget import ContextBudgetManager


class _FakeCtx:
    def __init__(self, tool_results, task="分析项目", history=None):
        self.tool_results = tool_results
        self._conversation_history = history or []
        self.task_description = task
        self.knowledge_context = ""
        self.forced_instructions = ""
        self.last_error = ""
        self.react_depth = 5
        self.active_todos = None
        self.session_id = "s1"
        self._session_id = "s1"
        self._pending_messages = []
        self._is_subagent = False
        self._pending_reply = ""
        # 让 _get_overflow_excess > 0 (触发压缩)
        self.max_context_chars = 100

    def __getattr__(self, name):
        # 兼容 budget 内访问的其它属性
        return ""


def _mk_entry(name, result="ok"):
    return {
        "tool_call": {"name": name, "arguments": {"path": f"/x/{name}.py"}},
        "success": True,
        "result": {"data": result},
    }


@pytest.fixture()
def budget(monkeypatch):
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
    return mgr


def test_summarize_runs_before_prune(budget, monkeypatch):
    """1) 正常路径: 摘要调用先于滑窗裁剪。"""
    order = []
    _orig_prune = budget._sliding_window_prune
    def spy_prune(ctx):
        order.append("prune")
        return False  # 裁完不超, 结束
    monkeypatch.setattr(budget, "_sliding_window_prune", spy_prune)

    _orig_gen = budget.generate_compaction_summary
    def spy_gen(entries, task=""):
        order.append("summarize")
        return _orig_gen(entries, task)
    monkeypatch.setattr(budget, "generate_compaction_summary", spy_gen)

    # mock router 不可用 → _llm_summarize 回退模板摘要 (spy_gen 被调)
    import core.engine.llm_backend as lbe
    class _NoRouter:
        def is_available(self): return False
    monkeypatch.setattr(lbe, "get_llm_router", lambda: _NoRouter())

    ctx = _FakeCtx(tool_results=[_mk_entry(f"f{i}") for i in range(10)])
    # 强制触发线: 把 _over_compact_trigger 打桩为 True
    monkeypatch.setattr(budget, "_over_compact_trigger", lambda c: True)
    monkeypatch.setattr(budget, "_estimate_total_tokens", lambda c: 100000)

    did = asyncio.run(budget.async_check_and_compact(ctx))
    assert did is True
    assert order == ["summarize", "prune"], f"应先摘要后裁剪, 实为 {order}"


def test_no_compactable_falls_back_to_prune_only(budget, monkeypatch):
    """2) 无可摘要旧条目 (compact_count=0): 降级只做裁剪, 不调摘要。"""
    order = []
    _orig_prune = budget._sliding_window_prune
    def spy_prune(ctx):
        order.append("prune")
        return False
    monkeypatch.setattr(budget, "_sliding_window_prune", spy_prune)

    _orig_gen = budget.generate_compaction_summary
    def spy_gen(entries, task=""):
        order.append("summarize")
        return _orig_gen(entries, task)
    monkeypatch.setattr(budget, "generate_compaction_summary", spy_gen)

    monkeypatch.setattr(budget, "_over_compact_trigger", lambda c: True)
    monkeypatch.setattr(budget, "_estimate_total_tokens", lambda c: 100000)
    # 让 _select_entries_to_compact 返回 0: 轮数 < min_rounds_before_compact
    monkeypatch.setattr(budget, "_select_entries_to_compact", lambda ctx, excess=None: 0)

    ctx = _FakeCtx(tool_results=[_mk_entry("a"), _mk_entry("b")])
    did = asyncio.run(budget.async_check_and_compact(ctx))
    assert did is True
    assert order == ["prune"], f"无摘要条目时只裁剪, 实为 {order}"


def test_summary_has_ledger_pointer(budget):
    """3) 摘要模板含"翻日志"指针 (search_history / conversation_ledger)。"""
    s = budget.generate_compaction_summary([_mk_entry("read_file")], "t")
    assert "search_history" in s, f"摘要应含 search_history 指针: {s}"
    assert "conversation_ledger" in s or "账本" in s, f"摘要应提账本: {s}"


def test_llm_fail_still_prunes_no_deadlock(budget, monkeypatch):
    """4) LLM 摘要失败 (router 不可用): 降级模板, 裁剪仍执行, 不死锁。"""
    import core.engine.llm_backend as lbe
    class _NoRouter:
        def is_available(self): return False
    monkeypatch.setattr(lbe, "get_llm_router", lambda: _NoRouter())

    monkeypatch.setattr(budget, "_over_compact_trigger", lambda c: True)
    monkeypatch.setattr(budget, "_estimate_total_tokens", lambda c: 100000)

    order = []
    _orig_prune = budget._sliding_window_prune
    monkeypatch.setattr(budget, "_sliding_window_prune",
                        lambda ctx: (order.append("prune"), False)[1])

    ctx = _FakeCtx(tool_results=[_mk_entry(f"f{i}") for i in range(10)])
    did = asyncio.run(budget.async_check_and_compact(ctx))
    assert did is True, "LLM 失败不应死锁, 应降级完成"
    assert "prune" in order, "降级路径裁剪仍要执行"


def test_rebuild_called_after_summary(budget, monkeypatch):
    """5) 摘要后 _rebuild_after_compaction 被调 (旧条目被摘要占位接管)。"""
    import core.engine.llm_backend as lbe
    class _NoRouter:
        def is_available(self): return False
    monkeypatch.setattr(lbe, "get_llm_router", lambda: _NoRouter())

    monkeypatch.setattr(budget, "_over_compact_trigger", lambda c: True)
    monkeypatch.setattr(budget, "_estimate_total_tokens", lambda c: 100000)
    monkeypatch.setattr(budget, "_sliding_window_prune", lambda ctx: False)

    called = {}
    _orig_rebuild = budget._rebuild_after_compaction
    def spy_rebuild(ctx, n, summary):
        called["n"] = n
        called["has_summary"] = bool(summary)
        return _orig_rebuild(ctx, n, summary)
    monkeypatch.setattr(budget, "_rebuild_after_compaction", spy_rebuild)

    ctx = _FakeCtx(tool_results=[_mk_entry(f"f{i}") for i in range(10)])
    did = asyncio.run(budget.async_check_and_compact(ctx))
    assert did is True
    assert called.get("has_summary") is True, "重建应带摘要"
    assert called.get("n", 0) > 0, "重建应覆盖被摘要的旧条目数"
