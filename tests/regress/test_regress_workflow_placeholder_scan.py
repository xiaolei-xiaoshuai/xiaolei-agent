"""回归守卫: workflow 生成脚本里的未替换占位符必须被门禁拒收 (2026-11-21 国际象棋事故)。

## 现场

LLM 生成的脚本 agent() #5 引用了本地文件 `xxx.js`，但脚本里没有任何 agent 写出它、
宿主也不存在 → 规则 c 拒收 → 打回 2 次仍不合格 → 降级单 agent。
`xxx` 是 LLM 不确定该写什么时塞的占位符，本不该流到交付。

## 修法

`lint_workflow_script` 末尾新增规则 g: 扫描未替换占位符 xxx/TODO/TBD/placeholder/
待填/占位 等，命中即拒收，并给出行号与具体 token。屏蔽 ${...} 动态插值与 // 注释
避免误杀。

守卫点:
  - 含 xxx.js / TODO / placeholder 的脚本被拒, 消息含具体 token 与行号
  - ${Date.now()}_xxx 动态名、// TODO 注释不误杀
  - GUIDE 合规示例/提示不再含裸 xxx (消除自相矛盾)
"""
from __future__ import annotations

from core.multi_agent_v2.workflow.workflow_contract import (
    WORKFLOW_CONTRACT_GUIDE,
    _mask_dynamic_and_comments,
    lint_workflow_script,
)


def _script_with(body: str) -> str:
    return (
        'export const meta = { name:"t", description:"", phases:[] };\n'
        "export default async function () {\n"
        "  phase('执行')\n"
        + body
        + "\n}\n"
    )


class TestPlaceholderRejected:
    def test_xxx_asset_ref_rejected(self):
        script = _script_with(
            '  await agent("读 ./xxx.js 并整合", { label: "final", timeout: 300 })'
        )
        v = lint_workflow_script(script)
        assert v, "引用 xxx.js 的脚本必须被占位符门禁拒收"
        assert any("占位符" in x and "xxx" in x for x in v), v

    def test_todo_and_placeholder_rejected(self):
        script = _script_with(
            '  await agent("TODO: 写报告", { label: "writer", timeout: 300 })'
        )
        v = lint_workflow_script(script)
        assert any("占位符" in x and "TODO" in x for x in v), v

    def test_violation_has_line_number(self):
        script = _script_with(
            '  await agent("写 placeholder 文件报告", { label: "writer", timeout: 300 })'
        )
        v = lint_workflow_script(script)
        assert any("第" in x and "行" in x for x in v), v


class TestNoFalsePositive:
    def test_dynamic_interpolation_not_flagged(self):
        # xxx 在 ${...} 插值内部（如 ${ctx["xxx"]} 节点 key）是合法的，应被屏蔽。
        script = _script_with(
            '  await agent(`写 ~/Desktop/out_${ctx["xxx"]}.html`, { label: "writer" })'
        )
        masked = _mask_dynamic_and_comments(script)
        assert "xxx" not in masked, f"${{{{...}}}} 动态名应被屏蔽: {masked!r}"
        v = lint_workflow_script(script)
        assert not any("占位符" in x for x in v), v

    def test_line_comment_not_flagged(self):
        script = _script_with(
            '  // TODO: 以后优化这里\n'
            '  await agent("写 ~/Desktop/report_final.md", { label: "writer" })'
        )
        masked = _mask_dynamic_and_comments(script)
        assert "TODO" not in masked, f"// 注释应被屏蔽: {masked!r}"
        v = lint_workflow_script(script)
        assert not any("占位符" in x for x in v), v

    def test_url_with_slashes_not_treated_as_comment(self):
        """字符串里的 https:// 不应被当成 // 注释起点而吞掉后面的占位符检测。"""
        script = _script_with(
            '  await agent("用 https://cdn.example.com/lib.js，写 ~/Desktop/xxx.md", '
            '{ label: "writer" })'
        )
        masked = _mask_dynamic_and_comments(script)
        assert "xxx" in masked, f"字符串里的 xxx 不该被 https:// 注释吞掉: {masked!r}"


class TestGuideConsistency:
    def test_guide_has_compliance_example(self):
        assert "合规示例" in WORKFLOW_CONTRACT_GUIDE

    def test_guide_no_bare_tmp_xxx_example(self):
        assert "/tmp/xxx" not in WORKFLOW_CONTRACT_GUIDE, \
            "GUIDE 里的 /tmp/xxx 示例会和占位符门禁自相矛盾"
