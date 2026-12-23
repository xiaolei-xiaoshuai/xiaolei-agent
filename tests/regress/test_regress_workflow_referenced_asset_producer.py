"""回归守卫 (2026-10-17 P2 遗留 → 2026-10-18 收口): workflow 产物引用的资源必须有产出者

来源: `Hermes执行记录/2026-10-17-orchestrate-JS编排链路诊断与修复.md` P2 —
"chess_final_game.html 引用 chess_engine_core.js / chess_pieces_logic.js，
但这俩 agent 被旧版循环检测杀了没写出 → HTML 打不开。workflow_contract 的产物
门禁只校验'产物文件名含 agent label'，不校验被引用文件是否存在 — 独立缺口。"

落地 (规则 c, 静态可判定的那一半): lint_workflow_script 新增 —
  产物 (写 .html/.md 的 agent) 里 src=/href=/require()/import() 引用的本地资源
  必须满足二者之一，否则违规:
    1. 本脚本某个 agent() 的写出路径含该 basename
    2. 宿主上已存在 (cwd / ~ / ~/Desktop / 写出路径所在目录)
  URL / 绝对路径 / ${} 动态名 / data: 跳过 (宁缺勿误杀)。

边界 (如实记录): "脚本里声明了要写但运行时 agent 被杀"是 P0 循环误杀的下游,
静态 lint 挡不住 — 归 DAG 级汇总核验 (实跑分析遗留 #8), 不在本守卫职责内。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.workflow.workflow_contract import (
    lint_workflow_script,
    violations_to_feedback,
)


def _script(html_refs: str = "chess_engine_core.js") -> str:
    """最小 workflow: 写 html 的 agent 引用 <html_refs>, 无人写该模块"""
    return (
        'export default async function() {\n'
        f'  await agent({{label: "html_final", prompt: "生成页面 <script src=\\"{html_refs}\\"></script>", '
        'write: "~/Desktop/html_final_chess.html", isFinal: true});\n'
        '}'
    )


def _script_with_writer() -> str:
    """合规形态: 另一个 agent 先写出被引用的模块"""
    return (
        'export default async function() {\n'
        '  await agent({label: "engine_core", prompt: "写引擎", '
        'write: "~/Desktop/engine_core_chess.js"});\n'
        '  await agent({label: "html_final", prompt: "生成页面 <script src=\\"engine_core_chess.js\\"></script>", '
        'write: "~/Desktop/html_final_chess.html", isFinal: true});\n'
        '}'
    )


class TestReferencedAssetMustHaveProducer:
    def test_reference_with_no_writer_rejected(self):
        """国际象棋事故原形: 引用没人写的本地模块 → 必须违规"""
        v = lint_workflow_script(_script())
        assert v, "引用了没人写出的本地资源应当违规"
        assert any("chess_engine_core.js" in x for x in v), f"违规信息应指明缺的资源: {v}"

    def test_reference_with_writer_accepted(self):
        """上游 agent 写出同一 basename → 通过"""
        assert lint_workflow_script(_script_with_writer()) == []

    def test_cdn_reference_not_flagged(self):
        """CDN 引用 (URL) 不查 — 静态判定外的事不误杀"""
        assert lint_workflow_script(_script(html_refs="https://cdn.jsdelivr.net/x.js")) == []

    def test_dynamic_ref_not_flagged(self):
        """${} 拼的动态名不查 (宁缺勿误杀)"""
        s = (
            'export default async function() {\n'
            '  await agent({label: "html_final", '
            'prompt: `页面 <script src="${dir}/engine.js"></script>`, '
            'write: "~/Desktop/html_final_chess.html", isFinal: true});\n'
            '}'
        )
        assert lint_workflow_script(s) == []

    def test_query_string_ref_matched_by_basename(self):
        """带 version query 的引用 (engine.js?v=2) 按 basename 判, 有产出者则通过"""
        s = _script_with_writer().replace("engine_core_chess.js\"></script>", "engine_core_chess.js?v=2\"></script>")
        assert lint_workflow_script(s) == []

    def test_feedback_mentions_resource_rule(self):
        """打回重生的反馈文本要告知资源规则 (LLM 才知道怎么修)"""
        fb = violations_to_feedback(lint_workflow_script(_script()))
        assert "写出" in fb and "label" in fb

    def test_incident_guard_still_passes(self):
        """既有契约不回归: 无 label 产物 / 无 agent 脚本, 原行为不变"""
        incident = (
            'export default async function() {\n'
            '  await agent({prompt: "生成报告", write: "~/Desktop/report_no_label.html"});\n'
            '}'
        )
        v = lint_workflow_script(incident)
        assert any("没有 label" in x for x in v), "规则 a 必须仍然生效"
        assert lint_workflow_script("export default async function() { phase('x'); log('y'); }") == []
