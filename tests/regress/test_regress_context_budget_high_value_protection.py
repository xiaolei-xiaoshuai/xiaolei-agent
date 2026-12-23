"""回归: context_budget LLM 兜底 pass 不得吃掉数据门证据条目 + summary_note 形状统一。

根因 (2026-10-06, 完成门极性修复让拒收循环跑更长后暴露):
  P1 char 口径触发线在 token 线下方就先压缩, 受害者选取按"最旧 N 条"前缀,
  最早那条常是 fetch_url (含数据条目) → 数据 grounding 门的证据被摘要掉,
  交付物校验失去 grounding; 且 summary_note 条目无 tool_call 键, 直接索引
  消费方 KeyError (b1 守卫 L453)。

修复位置:
  - context_budget.py _select_entries_to_compact: 前缀首条是高价值 tool
    (方案⑥ _HIGH_VALUE_TOOLS) → 本 pass 跳过 0 条; 否则可压缩上限截到
    首个高价值条目前, 只压低价值前缀。
  - context_budget.py _rebuild_after_compaction: summary_note 带
    tool_call/success/result 统一形状 (name=context_compaction)。

守卫目标 (hermetic, 纯函数断言):
  1) 最旧 compactable 条目是 fetch_url → _select_entries_to_compact 返回 0
  2) 最旧是低价值 (write_todos) + 第二条是 fetch_url → 返回 1 (只压前缀低价值)
  3) 全部低价值 → 行为不变 (按字符量取前缀)
  4) _rebuild_after_compaction 后 tool_results[0] 带 tool_call.name=context_compaction
"""
from types import SimpleNamespace

from core.multi_agent_v2.agents.context_budget import (
    ContextBudgetManager, _HIGH_VALUE_TOOLS,
)


def _ctx(entries):
    ns = SimpleNamespace(
        tool_results=list(entries),
        _conversation_history=None,
        knowledge_context="",
        plan=None,
        final_answer="",
        last_error="",
        task_description="",
        react_depth=0,
    )
    return ns


def _entry(name, size=100):
    return {"tool_call": {"name": name, "arguments": {}},
            "success": True, "result": "x" * size}


def _mgr():
    m = ContextBudgetManager(window_token_budget=12000,
                             protected_recent_turns=2,
                             min_rounds_before_compact=2,
                             safety_margin=2000,
                             min_prune_chars=1500)
    return m


def test_high_value_oldest_not_compacted():
    """fetch_url 是最旧 compactable 条目 → LLM 兜底 pass 跳过 (0 条)。"""
    m = _mgr()
    # 3 条: fetch(高价值, 最旧) + write + update_goal; protected=2 → compactable=1
    ctx = _ctx([_entry("fetch_url", 3000), _entry("write_file", 100),
                _entry("update_goal", 100)])
    assert m._select_entries_to_compact(ctx, excess=1302) == 0


def test_high_value_after_low_value_capped():
    """低价值在最旧, 高价值在第二 → 只压前缀里的低价值 (返回 1)。"""
    m = _mgr()
    ctx = _ctx([_entry("write_todos", 3000), _entry("fetch_url", 3000),
                _entry("update_goal", 100)])
    assert m._select_entries_to_compact(ctx, excess=1302) == 1


def test_all_low_value_behaviour_unchanged():
    """全低价值时按字符量取前缀 — 原有语义不变。"""
    m = _mgr()
    m.protected_recent_turns = 0  # 放开保护, 3 条都可压, 才能验证累计取前缀
    ctx = _ctx([_entry("write_todos", 3000), _entry("write_file", 3000),
                _entry("update_goal", 100)])
    # prune_target = max(1302+2000, 1500) = 3302 → 第一条 3000 不够, 累到第二条够
    assert m._select_entries_to_compact(ctx, excess=1302) == 2


def test_summary_note_has_uniform_tool_call_shape():
    """压缩占位条目必须带 tool_call/success/result, 直接索引不 KeyError。"""
    m = _mgr()
    ctx = _ctx([_entry("write_todos", 3000), _entry("write_file", 3000),
                _entry("update_goal", 100)])
    m._rebuild_after_compaction(ctx, 2, "摘要文本")
    note = ctx.tool_results[0]
    assert note["tool_call"]["name"] == "context_compaction"
    assert note["success"] is True
    assert "摘要文本" in str(note["result"])
    # 尾部保留未被压缩条目
    assert ctx.tool_results[1]["tool_call"]["name"] == "update_goal"
    assert "fetch_url" in _HIGH_VALUE_TOOLS  # 高价值集含数据抓取工具


def test_high_value_tools_cover_fetch_url():
    """数据门证据源 (fetch_url) 必须在保护集内, 否则本回归无意义。"""
    for tool in ("fetch_url", "read_file", "web_search"):
        assert tool in _HIGH_VALUE_TOOLS
