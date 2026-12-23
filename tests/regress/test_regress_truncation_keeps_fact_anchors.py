# tests/regress/test_regress_truncation_keeps_fact_anchors.py
"""回归守卫: T1a (P0-6 压缩回放高价值事实保护, 2026-11-30)。

来源: ARC-14 会话取证 (Hermes执行记录/2026-11-30-ARC14会话取证-他是怎么想的.md §4):
agent 15 秒内挖到「12 格 DIFF, 坐标 rows 0–1, cols 13–18」— 本轮最有价值的发现,
但 TruncationMiddleware 把旧工具结果改写成「[已截断: 仅保留摘要 | 关键值: …]」桩后,
坐标结构跟原文一起被抹掉 → 模型引用不到自己的发现, 44 条探针全部从头重推。

修复: text_utils.extract_fact_anchors 从原始结果里按 value-priority 抠
「坐标结构行 + 结论行 + 范围结论行」, TruncationMiddleware 挂进截断占位符
(「事实锚: …」段)。宁缺勿误杀: 不命中的行不提取; 系统回执行不算发现。

守卫点:
  1. 坐标行 (≥2 个 (r,c) 元组) 保留原文;
  2. 范围结论行 (数值区间+行/列/格 量词) 保留;
  3. 结论行 (diff/FAIL/通过… + 具体数字) 保留;
  4. 负向: 无发现文本 / 系统回执行 (✅ 已写入…) / 纯关键值 → 不出「事实锚」段;
  5. 坐标 >12 个 → 紧凑化 (+N 坐标), 总预算 ≤480 字符 (占位符仍"短");
  6. 中间件端到端: 旧结果改写后占位符含坐标, 近 N 轮不动;
  7. 回滚: XIAOLEI_FACT_ANCHOR=0 → 全关 (老行为)。
"""
import asyncio
import types

import pytest

from core.multi_agent_v2.agents.text_utils import extract_fact_anchors

_DIFF_OUTPUT = """
== 对照检查完成 ==
旧答案与标准答案 DIFF 12 格: (0,13) (0,14) (0,15) (0,16) (0,17) (0,18) (1,13) (1,14) (1,15) (1,16) (1,17) (1,18)
DIFF 集中在 rows 0-1, cols 13-18
验证结果: 9/10 通过
"""


class TestExtractFactAnchorsUnit:
    def test_coordinate_line_kept(self):
        anchors = extract_fact_anchors(_DIFF_OUTPUT)
        assert any("(0,13)" in a and "(1,18)" in a for a in anchors), \
            f"坐标结构行必须原文保留: {anchors}"

    def test_range_conclusion_kept(self):
        anchors = extract_fact_anchors(_DIFF_OUTPUT)
        assert any("rows 0-1" in a or "cols 13-18" in a for a in anchors), \
            f"范围结论行必须保留: {anchors}"

    def test_verdict_line_kept(self):
        anchors = extract_fact_anchors("验证结果: 9/10 通过")
        assert any("9/10" in a for a in anchors)

    def test_plain_text_no_anchors(self):
        """负向对照: 无坐标无结论的普通输出 → 空 (宁缺勿误杀)。"""
        assert extract_fact_anchors("已读取文件内容如下:\nalpha\nbeta\ngamma\n") == []

    def test_system_receipt_not_a_discovery(self):
        """系统回执 (✅ 已写入…) 不算高价值发现 → 不提取。"""
        assert extract_fact_anchors("✅ 已写入文件: /tmp/x.py (120 字符)") == []

    def test_truncated_placeholder_passthrough(self):
        assert extract_fact_anchors("[已截断: execute_python 早期结果，仅保留摘要]") == []

    def test_over_12_coords_compacted(self):
        line = " ".join(f"({i % 4},{i})" for i in range(20))
        anchors = extract_fact_anchors(line)
        assert len(anchors) == 1
        assert "(+8 坐标)" in anchors[0], "超 12 坐标必须紧凑化, 不能整行灌爆预算"

    def test_total_budget_capped(self):
        text = "\n".join(
            f"DIFF #{i}: (0,{i}) (1,{i}) (2,{i}) (3,{i}) 验证结果 {i}/10 通过"
            for i in range(30)
        )
        anchors = extract_fact_anchors(text)
        assert len(anchors) <= 4
        assert sum(len(a) for a in anchors) <= 480

    def test_env_off_rollback(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_FACT_ANCHOR", "0")
        assert extract_fact_anchors(_DIFF_OUTPUT) == [], "XIAOLEI_FACT_ANCHOR=0 必须回滚老行为"


class TestV2CompactionFactAnchors:
    """T1a/V2: 事实锚保护迁到新压缩机制 — 断言 12 格坐标进摘要 (老机制已删)."""
    def test_v2_summary_keeps_coord_anchor(self):
        from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
        e = [{"tool_call": {"name": "execute_python", "arguments": {}},
              "success": True, "result": _DIFF_OUTPUT}]
        summary = ContextBudgetManager().generate_compaction_summary(e, "解 ARC")
        assert "事实锚" in summary, f"摘要须带事实锚段: {summary}"
        assert "(0,13)" in summary and "(1,18)" in summary, f"坐标结构须保留: {summary}"
        assert "rows 0-1" in summary or "cols 13-18" in summary, f"范围结论须保留: {summary}"

    def test_v2_summary_env_off_rollback(self, monkeypatch):
        import importlib
        from core.multi_agent_v2.agents import context_budget as cb
        monkeypatch.setenv("XIAOLEI_FACT_ANCHOR", "0")
        importlib.reload(cb)
        e = [{"tool_call": {"name": "execute_python", "arguments": {}},
              "success": True, "result": _DIFF_OUTPUT}]
        summary = cb.ContextBudgetManager().generate_compaction_summary(e, "解 ARC")
        assert "事实锚" not in summary, "XIAOLEI_FACT_ANCHOR=0 须回滚事实锚段"
        monkeypatch.delenv("XIAOLEI_FACT_ANCHOR", raising=False)
        importlib.reload(cb)
