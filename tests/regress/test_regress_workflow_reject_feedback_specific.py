"""回归: 产物文件名红线拒收时，反馈必须给出具体改名示例，LLM 才改得动

## 现场（2026-11-03 18:08，国际象棋 ⑥ 编排实跑）

LLM 生成的 6 节点 DAG 里，`agent() #1 (label='arch_design')` 的产物路径是
`~/Desktop/chess_game/DESIGN.md`（DESIGN 里不含任何 label）→ 红线拒收。

旧 feedback 说「请改名为 '<该 agent label>_<语义名>md' 形式」—— 抽象到 LLM 两次打回
都改不对，整条 DAG 被降级成单 agent，多 agent 协作意图全丢。

修法：拒收时直接给出**具体的改名示例**（label 拼到文件名前面，保留原扩展名），
LLM 一次就能照抄改对。

守卫点：
  - DESIGN.md + label=arch_design → 反馈里必须含 `arch_design_DESIGN.md` 这个具体示例
  - 扩展名保留：.html 示例不许丢扩展名
  - 已含 label 的文件名不再提该示例（不误伤）
"""
import re

from core.multi_agent_v2.workflow.workflow_contract import (
    lint_workflow_script,
    violations_to_feedback,
)


def _script_with_design_md(label: str) -> str:
    return f"""
export const meta = {{ name: "t", description: "", phases: [] }};
export default async function () {{
  const ctx = await $dag({{
    design: () => agent(`设计，写入 ~/Desktop/chess_game/DESIGN.md`, {{ label: "{label}" }}),
    impl: {{
      depends: ["design"],
      task: () => agent(`实现`, {{ label: "impl_code", isFinal: true }})
    }}
  }})
  return ctx["impl"]
}}
"""


def test_feedback_contains_concrete_rename_example():
    """DESIGN.md + label=arch_design → 反馈必须含 `arch_design_DESIGN.md`。"""
    v = lint_workflow_script(_script_with_design_md("arch_design"))
    assert v, "DESIGN.md 没带 label 必须被拒"
    fb = violations_to_feedback(v)
    assert "arch_design_DESIGN.md" in fb, f"缺具体改名示例: {fb[:400]}"


def test_feedback_preserves_extension():
    """扩展名不许丢（.html 示例不能变成没扩展名的裸名）。"""
    v = lint_workflow_script(_script_with_design_md("arch_design"))
    assert v
    fb = violations_to_feedback(v)
    assert ".md" in fb, "示例丢了 .md 扩展名"
    assert "arch_design_DESIGN.md" in fb


def test_already_named_with_label_not_flagged():
    """反面对照：文件名已含 label → 不再被拒（不误伤）。"""
    script = """
export const meta = { name: "t", description: "", phases: [] };
export default async function () {
  const ctx = await $dag({
    design: () => agent(`设计，写入 ~/Desktop/chess_game/arch_design.md`, { label: "arch_design" }),
    impl: {
      depends: ["design"],
      task: () => agent(`实现`, { label: "impl_code", isFinal: true })
    }
  })
  return ctx["impl"]
}
"""
    v = lint_workflow_script(script)
    assert not v, f"已含 label 的文件名不该被拒: {v}"
