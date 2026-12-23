"""回归守卫: 生成期门禁拒收时给出「第几行 + 具体改法」(2026-11-21)。

## 现场

日志里拒收消息：
  "agent() 调用 #5 的产物引用了本地文件 xxx.js，但本脚本没有任何 agent 写它，宿主上也不存在"
缺行号、缺可照做的改法，LLM 两次打回仍改不对 → 降级单 agent。

## 修法

- lint_workflow_script 用 _line_of(script, pos) 把调用字符偏移换算成行号，
  违规前缀「第 N 行 agent() 调用 #idx」。
- 规则 c 改写为二选一具体改法：写出该模块（带 label）/ 改 CDN / 内联。
- violations_to_feedback 开头要求「逐条按行号修复」，结尾补占位符禁令。

守卫点:
  - 规则 a/b/c/d 的违规都带「第 N 行」
  - 规则 c 消息含「写出」「CDN」「内联」三选一改法
  - violations_to_feedback 含「行号」与「占位符」提示
"""
from __future__ import annotations

import re

from core.multi_agent_v2.workflow.workflow_contract import (
    lint_workflow_script,
    violations_to_feedback,
)


def test_rule_c_violation_has_line_and_concrete_fix():
    script = (
        'export const meta = { name:"t", description:"", phases:[] };\n'
        "export default async function () {\n"
        '  await agent({label: "html_final", '
        'prompt: "生成页面 <script src=\\"chess_engine_core.js\\"></script>", '
        'write: "~/Desktop/html_final_chess.html", isFinal: true});\n'
        "}\n"
    )
    v = lint_workflow_script(script)
    assert v, "引用未写出模块的脚本必须被拒"
    c = [x for x in v if "chess_engine_core.js" in x][0]
    assert re.search(r"第\s*\d+\s*行", c), f"规则 c 缺行号: {c}"
    assert "写出" in c and "CDN" in c and "内联" in c, f"规则 c 缺具体改法: {c}"


def test_rule_b_violation_has_line():
    script = (
        'export const meta = { name:"t", description:"", phases:[] };\n'
        "export default async function () {\n"
        '  await agent("写 ~/Desktop/DESIGN.md", { label: "arch_design" })\n'
        "}\n"
    )
    v = lint_workflow_script(script)
    b = [x for x in v if "DESIGN.md" in x][0]
    assert re.search(r"第\s*\d+\s*行", b), f"规则 b 缺行号: {b}"
    assert "arch_design_DESIGN.md" in b, "规则 b 的具体改名示例丢失"


def test_rule_a_violation_has_line():
    script = (
        'export const meta = { name:"t", description:"", phases:[] };\n'
        "export default async function () {\n"
        '  await agent("写 ~/Desktop/report_final.md")\n'
        "}\n"
    )
    v = lint_workflow_script(script)
    a = [x for x in v if "没有 label" in x][0]
    assert re.search(r"第\s*\d+\s*行", a), f"规则 a 缺行号: {a}"


def test_feedback_tells_llm_to_fix_by_line_and_bans_placeholders():
    fb = violations_to_feedback(["第 5 行 agent() 调用 #5: 示例违规"])
    assert "行号" in fb, f"打回反馈没要求按行号修复: {fb}"
    assert "占位符" in fb, f"打回反馈没提占位符禁令: {fb}"
    assert "第 5 行" in fb
