"""P0-2 回归: 子代理上下文压缩后任务目标不丢失。

根因 (context_budget.py + spawn.py):
  子代理内部 ReAct 触发 context_compactor 压缩，压缩摘要消息替代了原始 task
  全文 → "提取全部 15 轮报告条目"的目标不再完整挂在 prompt 里 → 模型读完 1 份
  就认为"够了"直接收尾（2026-09-17 session 3dfd5635 实测）。

修复位置:
  context_budget.py  _rebuild_after_compaction: task 不进摘要，压缩后以
                    system 消息 [任务锚点] 保留原文全文（只摘要 tool 结果）
  react_core.py      run_react(goal_anchor=...): 每轮 system 块复注任务锚点
  spawn.py           spawn_subagent: 给 run_react 传 goal_anchor=task 原文

守卫目标: 强制压缩后，messages 中 task 原文仍完整存在（非摘要形态）。
"""
from core.multi_agent_v2.agents.context_budget import ContextBudgetManager


class _FakeRunCtx:
    """最小 RunContext 替身 — 只给 _rebuild_after_compaction 需要的字段"""
    def __init__(self, task: str, tool_results: list, history: list):
        self.task_description = task
        self.tool_results = tool_results
        self._conversation_history = history
        self.knowledge_context = ""
        self._session_id = ""


def _make_entries(n: int, task: str) -> list:
    return [
        {"tool_call": {"name": "read_file", "arguments": {"path": f"r{i}.md"}},
         "result": f"第{i}轮工具结果内容……{task[:10]}", "success": True}
        for i in range(n)
    ]


class TestTaskSurvivesCompaction:
    def test_task_full_text_preserved_as_system_anchor(self):
        task = "整理小雷版agent代码疑点，依次读取并分析以下 16 份报告并汇总成最终报告"
        entries = _make_entries(20, task)
        ctx = _FakeRunCtx(task, entries, [
            {"role": "assistant", "content": "开始执行"},
            {"role": "tool", "content": "第1轮结果"},
        ])
        budget = ContextBudgetManager()
        # 强制一次压缩（绕过 overflow 判断，直接走重建）
        summary = "结构化摘要: 之前 18 轮工具调用结果"
        budget._rebuild_after_compaction(ctx, compacted_count=18, summary=summary)

        # task 原文必须仍在 messages 里（system 锚点形态），不被摘要替代
        # 注意: 既有 budget 截断只保留 index 0，故锚点必须插在 index 0 才能存活
        anchored = [m for m in ctx._conversation_history
                    if m.get("role") == "system" and "[任务锚点]" in str(m.get("content", ""))]
        assert anchored, "压缩后缺少 [任务锚点] system 消息"
        assert task in anchored[0]["content"], "任务原文未完整保留在锚点里"

    def test_task_anchor_at_index_zero_survives_truncation(self):
        """核心保证: 即使既有 budget 截断只保留 index 0，任务锚点仍存活"""
        task = "读取 a.md b.md c.md 汇总报告"
        entries = _make_entries(20, task)
        # 塞入较多历史让截断必然触发（keep_from > 1 → 只保 index 0 + 尾部）
        history = [{"role": "tool", "content": f"很长的工具结果{i}" * 50} for i in range(6)]
        ctx = _FakeRunCtx(task, entries, history)
        budget = ContextBudgetManager()
        budget._rebuild_after_compaction(ctx, 18, "结构化摘要")
        # 任务锚点一定还在（在 index 0 或尾部），task 原文可见
        joined = "\n".join(str(m.get("content", "")) for m in ctx._conversation_history)
        assert task in joined, "截断后任务原文丢失 — 压缩导致子代理目标丢失回归"

    def test_anchor_deduped_on_second_compaction(self):
        task = "读取 a.md 和 b.md 汇总"
        entries = _make_entries(20, task)
        ctx = _FakeRunCtx(task, entries, [
            {"role": "assistant", "content": "x"}, {"role": "tool", "content": "y"},
        ])
        budget = ContextBudgetManager()
        budget._rebuild_after_compaction(ctx, 18, "摘要一")
        budget._rebuild_after_compaction(ctx, 18, "摘要二")
        anchors = [m for m in ctx._conversation_history
                   if m.get("role") == "system" and "[任务锚点]" in str(m.get("content", ""))]
        assert len(anchors) == 1, f"多次压缩应去重任务锚点，实际 {len(anchors)}"

    def test_no_task_no_anchor(self):
        entries = _make_entries(10, "")
        ctx = _FakeRunCtx("", entries, [{"role": "tool", "content": "z"}])
        budget = ContextBudgetManager()
        budget._rebuild_after_compaction(ctx, 8, "摘要")
        anchors = [m for m in ctx._conversation_history
                   if m.get("role") == "system" and "[任务锚点]" in str(m.get("content", ""))]
        assert anchors == [], "task 为空不应注入任务锚点"


class TestGoalAnchorPlumbing:
    """P0-2B/C: run_react 接收 goal_anchor 并落到 ctx，spawn 传 task 原文。"""

    def test_run_react_accepts_goal_anchor(self):
        import inspect
        from core.multi_agent_v2.agents.react_core import run_react
        sig = inspect.signature(run_react)
        assert "goal_anchor" in sig.parameters, "run_react 缺少 goal_anchor 参数"

    def test_spawn_passes_goal_anchor(self):
        import inspect
        from core.multi_agent_v2.agents import subagent
        src = inspect.getsource(subagent.spawn_subagent)
        assert "goal_anchor=task_description" in src, "spawn_subagent 未把 task 原文作为 goal_anchor 传入"

    def test_expected_reads_parsing(self):
        from core.multi_agent_v2.agents.subagent.spawn import _extract_expected_reads
        # 枚举式 → 能解析出文件
        got = _extract_expected_reads("请依次读取并分析以下报告: a.md b.py c.json 汇总")
        assert "a.md" in got and "b.py" in got and "c.json" in got
        # 不枚举 → 空（收尾守卫跳过，不误伤）
        assert _extract_expected_reads("写一份分析总结即可") == []
