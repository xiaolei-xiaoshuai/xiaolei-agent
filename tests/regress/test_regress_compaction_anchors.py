# tests/regress/test_regress_compaction_anchors.py
"""压缩锚点兜底回归守卫 — 治"LLM 压缩超时退回模板摘要糊掉上轮任务"

真实 CLI 验证发现: deepseek-harness 分析任务卡在中间态, 新会话说"就这么执行吧"
时 LLM 靠 search_history 翻历史 → 历史多 → LLM 压缩 60s 超时 → 退回模板摘要
(context_budget.py:322) → "上轮任务=分析deepseek写报告"被糊掉 → LLM 反问"你指哪个"。

修复(对标 hermes H12 + H4/H9):
- session_memory_compaction: 摘要置顶"当前未决任务"(最近 user 原始问逐字),
  加已完成动作/涉及文件/最近报错锚点, 加 handoff 硬指令前缀
- context_budget.generate_compaction_summary: 模板摘要加 handoff 前缀 + 置顶
  task_description(当前未决任务), LLM 超时/失败兜底不再糊掉语义层

治本: 压缩失败/超时时, "上轮在干嘛"靠本地锚点保留, 不依赖 LLM 摘要质量。
"""
import pytest


class TestSessionMemoryAnchors:
    def test_summary_leads_with_open_task(self):
        """摘要必须置顶"当前未决任务"(最近 user 原始问逐字)"""
        from core.memory.session_memory_compaction import SessionMemoryCompaction
        c = SessionMemoryCompaction()
        msgs = [
            {"role": "user", "content": "分析 /Users/x/deepseek-harness 并在桌面生成报告"},
            {"role": "assistant", "content": "正在分析...",
             "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": "/Users/x/deepseek-harness/README.md"}}}]},
            {"role": "tool", "content": "No such file or directory"},
        ]
        res = c.compact(msgs)
        summary_text = res["summary_text"]
        # 置顶: 未决任务节在最前
        assert "当前未决任务" in summary_text, "摘要应置顶'当前未决任务'"
        assert summary_text.index("当前未决任务") < summary_text.index("## 涉及文件") if "## 涉及文件" in summary_text else True
        # 锚点: 涉及文件保留
        assert "/Users/x/deepseek-harness/README.md" in summary_text, "应保留涉及文件锚点"
        # 锚点: 报错保留
        assert "No such file" in summary_text, "应保留最近报错 blocker"

    def test_handoff_prefix_injected(self):
        """摘要消息应带 handoff 硬指令前缀(防误重启旧任务/反问)"""
        from core.memory.session_memory_compaction import SessionMemoryCompaction, COMPACTION_HANDOFF_PREFIX
        c = SessionMemoryCompaction()
        res = c.compact([{"role": "user", "content": "分析 X"}])
        summary_msg = res["summary_messages"][0]
        assert COMPACTION_HANDOFF_PREFIX in summary_msg["content"], "摘要应带 handoff 前缀"
        assert "REFERENCE ONLY" in summary_msg["content"]


class TestBudgetTemplateSummary:
    def test_template_summary_has_task_and_prefix(self):
        """模板摘要(LLM 兜底)应置顶 task_description + 带 handoff 前缀"""
        from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
        m = ContextBudgetManager()
        entries = [
            {"tool_call": {"name": "read_file", "arguments": {"path": "/a/README.md"}},
             "success": True, "result": {"output": "ok"}},
            {"tool_call": {"name": "execute_shell", "arguments": {}},
             "success": False, "result": {"error": "boom"}},
        ]
        s = m.generate_compaction_summary(entries, task_description="分析 deepseek-harness 并生成报告")
        # 置顶未决任务
        assert "分析 deepseek-harness" in s, "模板摘要应保留当前未决任务"
        assert "当前未决任务" in s
        # handoff 前缀
        from core.memory.session_memory_compaction import COMPACTION_HANDOFF_PREFIX
        assert COMPACTION_HANDOFF_PREFIX in s, "模板摘要应带 handoff 前缀"
        # 锚点: 涉及文件 + 报错
        assert "/a/README.md" in s, "应保留涉及文件"
        assert "boom" in s, "应保留报错"

    def test_template_summary_empty_entries_returns_task(self):
        """空 entries 时仍返回 task_description(置顶), 不再是空串"""
        from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
        m = ContextBudgetManager()
        s = m.generate_compaction_summary([], task_description="分析 deepseek-harness")
        assert "分析 deepseek-harness" in s, "空 entries 也应保留未决任务"
