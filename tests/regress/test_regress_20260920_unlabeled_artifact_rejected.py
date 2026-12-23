# tests/regress/test_regress_20260920_unlabeled_artifact_rejected.py
"""2026-09-20 事故回归守卫 — LLM 生成 workflow 的产物文件名必须带 agent label

事故 2026-09-20 (session ex_14c73550 "生成报告" agent): LLM 自由生成的
JS Workflow 里, 8 个并行 agent 在桌面同一目录互写文件且文件名与 agent 无关:
  - github-hot-analysis.md / analysis_report_20260920_2111.html 等无主文件名,
    无法追溯谁写谁覆盖 (热门 Topics 报告 21:10 的内容被 Star 分支 21:13 整体覆盖)
  - "生成报告" agent 只拿到文本指针, 上游真实数据 (trending_data.json) 丢失

修复 (折中, 用户确认): 不强制 workflow 结构/模板; 唯一硬门禁 =
产物文件路径 (.html/.htm/.md) 文件名必须包含某个 agent 的 label。
LLM 生成的脚本 lint 不达标 → 带违规反馈重生成 1 次 → 仍不达标回退单 agent 模板。
守卫: core/multi_agent_v2/workflow/workflow_contract.py :: lint_workflow_script
"""

from core.multi_agent_v2.workflow.workflow_contract import lint_workflow_script

INCIDENT_SCRIPT = """
export const meta = { name: "GitHub 深度分析", description: "d", phases: [] };
export default async function() {
  phase("生成报告");
  return await agent(
    `综合三份分析, 撰写最终报告并保存到桌面 (路径: ~/Desktop/github-hot-analysis.md)`,
    { label: "report", timeout: 600 },
  );
}
"""


def test_incident_unlabeled_artifact_rejected():
    violations = lint_workflow_script(INCIDENT_SCRIPT)
    assert any("github-hot-analysis.md" in v for v in violations)


def test_same_script_compliant_naming_passes():
    fixed = INCIDENT_SCRIPT.replace("github-hot-analysis.md", "report_最终汇总.md")
    assert lint_workflow_script(fixed) == []


def test_user_curated_scripts_not_blocked_by_new_rule_shape():
    # 无 agent() 调用的纯编排脚本不受门禁影响 (不误杀)
    assert lint_workflow_script("export default async function() { phase('x'); log('y'); }") == []
