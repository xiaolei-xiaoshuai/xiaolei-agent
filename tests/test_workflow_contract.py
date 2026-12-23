"""
Workflow 产物命名契约（lint）测试

事故 2026-09-20 "GitHub 热门项目深度分析"任务: LLM 生成的 workflow 里
agent 产物文件名与 label 无关 (github-hot-analysis.md / analysis_report_*.html),
并行 8 个 agent 互写桌面文件互相覆盖。

折中方案 (用户确认): 不强制 workflow 结构/模板, 唯一硬门禁 =
产物文件路径 (.html/.md) 文件名必须包含某个 agent 的 label。
"""

import os
import sys
import textwrap

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.multi_agent_v2.workflow.workflow_contract import (
    WORKFLOW_CONTRACT_GUIDE,
    lint_workflow_script,
    normalize_label,
    violations_to_feedback,
)

COMPLIANT_SCRIPT = textwrap.dedent(
    '''
    export const meta = {
        name: "demo",
        description: "d",
        phases: [{title: "收集"}, {title: "报告"}],
    };

    export default async function() {
        globalThis._globalTask = `收集 GitHub trending 并产出报告`;
        phase("收集");
        const collect = await parallel([
            () => agent(`抓取周榜数据, 报告写入 ~/Desktop/trending_top_周榜.html, 原始数据写入 ~/Desktop/trending_top_data.json`, { label: "trending_top", timeout: 300 }),
            () => agent(`Star 增速 Top10, 报告写入 ~/Desktop/star_growth_增速.md`, { label: "star_growth", timeout: 300 }),
        ]);
        phase("报告");
        return await agent(
            `综合两份报告 (~/Desktop/trending_top_周榜.html 与 ~/Desktop/star_growth_增速.md), 产出最终报告 ~/Desktop/report_final_汇总.html`,
            { label: "report_final", isFinal: true },
        );
    }
    ''',
)


class TestLintPass:
    def test_compliant_script_passes(self):
        assert lint_workflow_script(COMPLIANT_SCRIPT) == []

    def test_no_agent_calls_passes(self):
        script = "export const meta = {name: 'x'};\nexport default async function() { phase('p'); log('l'); }\n"
        assert lint_workflow_script(script) == []

    def test_urls_in_prompt_ignored(self):
        script = textwrap.dedent(
            """
            export default async function() {
                return await agent(`参考 https://raw.githubusercontent.com/a/b/report.html 与 https://github.com/trending, 写 ~/Desktop/ref_doc_报告.html`, { label: "ref_doc", timeout: 120 });
            }
            """
        )
        assert lint_workflow_script(script) == []

    def test_dynamic_paths_skipped(self):
        script = textwrap.dedent(
            """
            export default async function() {
                return await agent(`写入 ~/Desktop/${Date.now()}.html 动态名`, { label: "dyn_agent", timeout: 120 });
            }
            """
        )
        # 动态路径静态不可判定 → 跳过不误杀
        assert lint_workflow_script(script) == []

    def test_json_paths_not_hard_checked(self):
        script = textwrap.dedent(
            """
            export default async function() {
                return await agent(`把数据存到 ~/Desktop/data.json, 报告存 ~/Desktop/a_rep_报告.html`, { label: "a_rep", timeout: 120 });
            }
            """
        )
        # .json 无 label 不硬查, 但 .html 有 label → 通过
        assert lint_workflow_script(script) == []

    def test_label_spaces_normalized(self):
        script = textwrap.dedent(
            """
            export default async function() {
                return await agent(`写 ~/Desktop/Trending榜_周榜.html`, { label: "Trending 榜", timeout: 120 });
            }
            """
        )
        assert lint_workflow_script(script) == []

    def test_cross_reference_with_upstream_label_passes(self):
        # 下游引用上游带 label 的文件名 → 归属可追溯, 放行
        script = textwrap.dedent(
            """
            export default async function() {
                const a = await agent(`写 ~/Desktop/collect_a_结果.md`, { label: "collect_a", timeout: 120 });
                return await agent(`基于 ~/Desktop/collect_a_结果.md 写 ~/Desktop/final_b_汇总.md`, { label: "final_b", timeout: 120 });
            }
            """
        )
        assert lint_workflow_script(script) == []


class TestLintReject:
    def test_incident_style_unlabeled_md_rejected(self):
        script = textwrap.dedent(
            """
            export default async function() {
                return await agent(`综合三份分析, 最终报告保存到 ~/Desktop/github-hot-analysis.md`, { label: "report", timeout: 600 });
            }
            """
        )
        violations = lint_workflow_script(script)
        assert any("github-hot-analysis.md" in v for v in violations)

    def test_agent_without_label_rejected(self):
        script = textwrap.dedent(
            """
            export default async function() {
                return await agent(`写报告到 ~/Desktop/某报告.html`, { timeout: 120 });
            }
            """
        )
        violations = lint_workflow_script(script)
        assert len(violations) == 1
        assert "没有 label" in violations[0]

    def test_unlabeled_cross_reference_rejected(self):
        # 下游引用了不带任何 label 的上游文件 (事故原样: analysis_report_2111.html)
        script = textwrap.dedent(
            """
            export default async function() {
                const a = await agent(`写 ~/Desktop/collect_a_结果.md`, { label: "collect_a", timeout: 120 });
                return await agent(`基于 analysis_report_20260920_2111.html 写 ~/Desktop/final_b_汇总.md`, { label: "final_b", timeout: 120 });
            }
            """
        )
        violations = lint_workflow_script(script)
        assert any("analysis_report_20260920_2111.html" in v for v in violations)

    def test_feedback_text_contains_violations(self):
        violations = lint_workflow_script(
            "export default async function(){ return agent(`写 ~/Desktop/x.html`, {label:'y'}); }"
        )
        assert violations
        fb = violations_to_feedback(violations)
        assert "x.html" in fb and "label" in fb


class TestGuideAndNormalize:
    def test_guide_has_structure_free_and_redline(self):
        assert "自由" in WORKFLOW_CONTRACT_GUIDE
        assert "label" in WORKFLOW_CONTRACT_GUIDE
        assert "红线" in WORKFLOW_CONTRACT_GUIDE

    def test_normalize_label(self):
        assert normalize_label("Trending 榜") == "trending榜"
        assert normalize_label("a_b-c") == "abc"
        assert normalize_label("") == ""


class TestChatHandlerWiring:
    """chat_handler 已接入契约门禁 (静态接线检查, 避免重 CLI 依赖)"""

    def test_chat_handler_calls_lint(self):
        import pathlib

        src = (
            pathlib.Path(__file__).parent.parent
            / "cli" / "handlers" / "chat_handler.py"
        ).read_text(encoding="utf-8")
        assert "lint_workflow_script" in src
        assert "WORKFLOW_CONTRACT_GUIDE" in src
        assert "violations_to_feedback" in src
