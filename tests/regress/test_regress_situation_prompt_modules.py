"""回归守卫: 情况提示词分类模块 (OpenCode 式"分类 + 按需加载")。

2026-11-16 重构: 把硬编码在 .py 里的三段"情况提示词"抽成独立 system/*.txt:
  - system/compaction.txt      上下文压缩后行为规范 (context_budget.py)
  - system/goal_resume.txt     目标断点续跑块 (react_core.py)
  - system/goal_discipline.txt 首轮任务目标纪律句 (react_core.py)

守卫三件事:
  1. 模块存在且非空、含关键锚点;
  2. 模板渲染结果与原来的硬编码字符串**逐字一致**(零行为变化);
  3. 注入点源码确实引用了对应模块 (防改回硬编码)。
"""
from core.multi_agent_v2.prompts import get_builder

_B = get_builder()


def _src(rel: str) -> str:
    import os
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    return (root / rel).read_text(encoding="utf-8")


class TestSituationPromptModulesExist:
    def test_compaction_module(self):
        txt = _B.load("system/compaction")
        assert "压缩后行为规范" in txt
        assert "不要从头重做" in txt
        assert "{count}" in txt and "{summary}" in txt

    def test_goal_resume_module(self):
        txt = _B.load("system/goal_resume")
        assert "<goal_resume>" in txt and "</goal_resume>" in txt
        for k in ("exit_reason", "rounds_done", "orig_task", "files_written",
                  "progress_note", "blocked_reason"):
            assert "{" + k + "}" in txt, f"缺占位符 {k}"

    def test_goal_discipline_module(self):
        txt = _B.load("system/goal_discipline")
        assert "【纪律】" in txt and "核心交付物" in txt


class TestByteForByteCompatibility:
    """模板渲染 == 原硬编码字符串 — 保证抽取零行为变化。"""

    def test_compaction_renders_identically(self):
        count, summary = 5, "SUM"
        orig = (
            f"[上下文已压缩] 之前的 {count} 轮交互已被压缩为以下摘要，"
            f"请基于此继续完成任务：\n\n{summary}\n\n"
            f"压缩后行为规范：\n"
            f"1. 不要从头重做：基于摘要里已确认的结论干活，只补做未完成的部分。\n"
            f"2. 压缩后重查重读素材是正常（旧对话细节已压缩），不是「无进展」；"
            f"只是别重复同一条已经失败的操作。\n"
            f"3. 照常继续任务，无需向用户提及「上下文被压缩过」。"
        )
        new = _B.load("system/compaction").format(count=count, summary=summary).rstrip("\n")
        assert new == orig

    def test_goal_resume_renders_identically(self):
        v = dict(exit_reason="middleware_kill", rounds_done=7, orig_task="写报告",
                 files_written="a.py, b.py", progress_note="写了一半", blocked_reason="超时")
        orig = (
            f"<goal_resume>\n"
            f"检测到上次未完成的目标（{v['exit_reason']} 收尾，"
            f"已进行 {v['rounds_done']} 轮）：\n"
            f"- 原任务: {v['orig_task']}\n"
            f"- 已写入文件: {v['files_written']}\n"
            f"- 上次进度: {v['progress_note']}\n"
            f"- 上次阻塞: {v['blocked_reason']}\n"
            f"检查这些已有产物，从断点继续，不要重做已完成的部分。\n"
            f"</goal_resume>"
        )
        new = _B.load("system/goal_resume").format(**v).rstrip("\n")
        assert new == orig

    def test_goal_discipline_renders_identically(self):
        orig = ("【纪律】始终围绕上述目标推进。不要因为看到中间文件/已有产物就跑偏去"
                "读取无关内容或整理目录。完成任务的核心交付物(报告/文件/答案)才是终点。")
        assert _B.load("system/goal_discipline").rstrip("\n") == orig


class TestInjectionPointsUseModules:
    """注入点源码引用模块 — 防止有人把模板改回硬编码字符串。"""

    def test_context_budget_uses_compaction_module(self):
        src = _src("core/multi_agent_v2/agents/context_budget.py")
        assert '"system/compaction"' in src
        assert "from ..prompts import get_builder" in src

    def test_react_core_uses_goal_modules(self):
        src = _src("core/multi_agent_v2/agents/react_core.py")
        assert '"system/goal_resume"' in src
        assert "'system/goal_discipline'" in src
