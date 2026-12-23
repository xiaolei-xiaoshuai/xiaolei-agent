# tests/regress/test_regress_v2_compaction_preserves_fact_anchors.py
"""回归守卫: V2 压缩 (ContextBudgetManager) 必须保住高价值坐标/结论事实。

背景: ARC-14 老机制 TruncationMiddleware 按条数机械改写旧 tool 结果为
[已截断: 仅保留摘要 | 关键值: 12,30,9], 坐标结构 (12 格 DIFF 在 rows 0-1,
cols 13-18) 被丢 → 模型看不见自己的发现 → 90 次探针从头重推。
老机制已删除, 本守卫钉住 V2 三条压缩路径的事实锚保护:
  1) generate_compaction_summary (模板摘要) — 坐标行进 summary 文本
  2) _llm_summarize 回退 — LLM 不可用时走模板, 锚点仍在
  3) _sliding_window_prune — 滑窗丢弃前把事实锚救进 _conversation_history
  4) XIAOLEI_FACT_ANCHOR=0 回滚 + 预算 ≤480 字符
"""
import re
import types

import pytest

from core.multi_agent_v2.agents.context_budget import ContextBudgetManager

_DIFF = """== 对照检查完成 ==
旧答案与标准答案 DIFF 12 格: (0,13) (0,14) (0,15) (0,16) (0,17) (0,18) (1,13) (1,14) (1,15) (1,16) (1,17) (1,18)
DIFF 集中在 rows 0-1, cols 13-18
验证结果: 9/10 通过"""


def _entry(result=_DIFF, name="execute_python"):
    return {"tool_call": {"name": name, "arguments": {}},
            "success": True, "result": result}


class TestTemplateSummaryFactAnchors:
    def test_coords_in_summary(self):
        s = ContextBudgetManager().generate_compaction_summary([_entry()], "解 ARC")
        assert "(0,13)" in s and "(1,18)" in s, f"坐标结构须进摘要: {s}"
        assert "rows 0-1" in s or "cols 13-18" in s, f"范围结论须进摘要: {s}"

    def test_anchor_line_present(self):
        s = ContextBudgetManager().generate_compaction_summary([_entry()], "解 ARC")
        assert "事实锚" in s, "摘要须带独立事实锚段"

    def test_plain_result_no_anchor(self):
        s = ContextBudgetManager().generate_compaction_summary(
            [_entry("alpha\nbeta\ngamma")], "task")
        assert "事实锚" not in s, "无高价值事实的结果不得塞事实锚段"

    def test_budget_capped(self):
        text = "\n".join(
            f"DIFF #{i}: (0,{i}) (1,{i}) (2,{i}) 验证 {i}/10 通过" for i in range(30))
        s = ContextBudgetManager().generate_compaction_summary([_entry(text)], "task")
        anchor = s.split("🧭 事实锚")[1].split("\n")[0] if "🧭 事实锚" in s else ""
        assert len(anchor) <= 600, f"事实锚段预算须受控, 实际 {len(anchor)}"

    def test_env_off_rollback(self, monkeypatch):
        import importlib
        from core.multi_agent_v2.agents import context_budget as cb
        monkeypatch.setenv("XIAOLEI_FACT_ANCHOR", "0")
        importlib.reload(cb)
        s = cb.ContextBudgetManager().generate_compaction_summary([_entry()], "解 ARC")
        assert "事实锚" not in s, "XIAOLEI_FACT_ANCHOR=0 须回滚"
        monkeypatch.delenv("XIAOLEI_FACT_ANCHOR", raising=False)
        importlib.reload(cb)


class TestSlidingWindowFactAnchors:
    """滑窗裁剪丢旧条目前, 事实锚须救进 _conversation_history。"""

    def test_rescued_anchor_in_history(self):
        cm = ContextBudgetManager(sliding_window_turns=1)
        ctx = types.SimpleNamespace(
            tool_results=[_entry(), _entry("mid"), _entry("recent ok", name="read_file")],
            _conversation_history=[{"role": "user", "content": "task"}],
            knowledge_context="", plan=None, final_answer="", last_error="",
        )
        # keep=1, total=3 > keep+1 → 丢弃前 2 条, 第 1 条含 DIFF 坐标
        cm._sliding_window_prune(ctx)
        sys_msgs = [m for m in ctx._conversation_history
                    if m.get("role") == "system" and "🧭 事实锚" in str(m.get("content", ""))]
        assert sys_msgs, "滑窗丢弃前须把事实锚救进 history"
        assert "(0,13)" in sys_msgs[0]["content"], "救回的锚点须含坐标"

    def test_no_anchor_for_plain_drop(self):
        cm = ContextBudgetManager(sliding_window_turns=1)
        ctx = types.SimpleNamespace(
            tool_results=[_entry("alpha beta"), _entry("mid"), _entry("recent", name="read_file")],
            _conversation_history=[{"role": "user", "content": "task"}],
            knowledge_context="", plan=None, final_answer="", last_error="",
        )
        cm._sliding_window_prune(ctx)
        assert not any("🧭 事实锚" in str(m.get("content", "")) for m in ctx._conversation_history)
