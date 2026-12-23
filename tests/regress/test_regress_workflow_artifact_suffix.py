"""P0: workflow 产物 .js 后缀 + 浏览器/HTML 语境 → lint 违规（后缀/内容一致性）。

事故 2026-10-28 run 1793149936（贪吃蛇）: 整合节点把完整 HTML 写成
integrated_game_snake_game.js，浏览器双击 .js 按纯文本渲染，游戏打不开。
根因: workflow_contract._ARTIFACT_EXTS_RE 只认 html/htm/md/markdown，
.js 产物路径被 _artifact_paths 过滤掉，lint 根本看不到整合节点的产物。

红线:
- 纯 JS 模块（engine.js，prompt 不提浏览器/HTML）不能被误杀
- 规则 a/b/c（label-in-name）不得回归
"""
import json
import os
import re
from pathlib import Path

from core.multi_agent_v2.workflow.workflow_contract import (
    lint_workflow_script,
    _artifact_paths,
)

HERE = Path(__file__).parent


def _real_snake_script():
    """真实 1793149936 快照里的 LLM 生成脚本（负向对照锚点）。"""
    snap = os.path.expanduser("~/.xiaolei/workflow_runs/1793149936_贪吃蛇游戏开发.json")
    if os.path.exists(snap):
        d = json.load(open(snap))
        if d.get("script"):
            return d["script"]
    # 快照被清时回退到内嵌副本（与快照 script 字段逐字一致的关键片段）
    return """
export const meta = { name: "贪吃蛇", phases: [] }
export default async function () {
  const ctx = await $dag({
    integrated_game: {
      depends: ["engine_module"],
      task: () => agent(
        `将引擎模块整合为自包含浏览器文件，浏览器直接打开即可运行。
 使用 write_file 写入 ~/Desktop/integrated_game_snake_game.js`,
        { label: "integrated_game" }
      ),
    },
  })
  return ctx["integrated_game"]
}
"""


class TestJsArtifactVisibleToLint:
    """_artifact_paths 必须能看到 .js 产物路径（门禁视野修复）。"""

    def test_js_path_extracted(self):
        paths = [t for t, _ in _artifact_paths("写入 ~/Desktop/integrated_game_snake_game.js")]
        assert paths, "js 产物路径被 _artifact_paths 过滤掉，lint 永远看不见"

    def test_html_path_still_extracted(self):
        paths = [t for t, _ in _artifact_paths("写入 ~/Desktop/integrated_game_snake_game.html")]
        assert paths, "html 路径提取回归"


class TestSuffixContentMismatchViolation:
    """规则 d: .js 产物 + prompt 语境（浏览器直接打开/HTML/双击运行）→ 违规。"""

    def test_js_with_browser_context_rejected(self):
        script = """
export const meta = { name: "游戏整合", phases: [] }
export default async function () {
  return await agent(
    `把两个模块整合为一个自包含的浏览器文件，浏览器直接打开即可运行。
 使用 write_file 写入 ~/Desktop/integrated_game_snake_game.js`,
    { label: "integrated_game" }
  )
}
"""
        v = lint_workflow_script(script)
        assert v, "整合 .js 产物 + '浏览器直接打开' 语境必须违规（后缀/内容不一致）"
        assert any("html" in x.lower() or "后缀" in x for x in v), f"违规文本应指向改用 .html: {v}"

    def test_js_with_double_click_context_rejected(self):
        script = """
export const meta = { name: "游戏", phases: [] }
export default async function () {
  return await agent(
    `整合为单文件，用户双击即可玩。写入 ~/Desktop/game_snake.js`,
    { label: "game" }
  )
}
"""
        assert lint_workflow_script(script), "双击即可玩 + .js 后缀必须违规"

    def test_integration_node_with_js_inputs_and_html_output_not_killed(self):
        """⑩ 误杀回归（run pat10_run2）：整合节点 prompt 点名输入模块 src/*.js
        + "整合成可双击打开的 index.html" → 整条多 agent 脚本被判规则 d 违规 →
        静默降级单 agent。同一次调用已产出 .html，.js 是输入不是交付物。"""
        script = """
export const meta = { name: "打砖块", phases: [] }
export default async function () {
  return await agent(
    `读取 src/engine.js、src/blocks.js、src/renderer.js，
 整合成可双击打开的 index.html，写到 /tmp/pat10/index.html`,
    { label: "integrate" }
  )
}
"""
        v = lint_workflow_script(script)
        assert v == [], f"整合节点（.js 输入 + .html 交付）被误杀: {v}"

    def test_browsable_context_far_from_js_path_not_flagged(self):
        """语境离 .js 路径很远（描述的是另一个文件）不该命中规则 d。"""
        script = """
export const meta = { name: "混合", phases: [] }
export default async function () {
  await agent(`用 write_file 写 src/physics.js，包含重力与碰撞常量。`, { label: "physics" })
  await agent(
    `把各模块合并，最终产物双击即可打开，文件名 README 里的说明保持一致。`,
    { label: "merge" }
  )
}
"""
        v = lint_workflow_script(script)
        assert v == [], f"语境与 .js 路径无关却被判违规: {v}"

    def test_pure_js_module_not_killed(self):
        """负向对照: 纯 JS 模块（engine.js，语境不提浏览器/HTML）不得误杀。"""
        script = """
export const meta = { name: "引擎", phases: [] }
export default async function () {
  return await agent(
    `用 write_file 实现贪吃蛇引擎模块，写入 ~/Desktop/engine_snake_engine.js，
 包含游戏循环、碰撞检测、状态管理。导出 SnakeEngine 类供 UI 模块调用。`,
    { label: "engine" }
  )
}
"""
        v = lint_workflow_script(script)
        assert v == [], f"纯 JS 模块被误杀: {v}"

    def test_js_module_without_label_not_killed(self):
        """⑩ 模板合法 .js 模块（collision.js / renderer.js，不含 label 前缀、
        语境不提浏览器）不得被规则 b 误杀 —— 纯 JS 模块命名是 LLM 自由空间。

        2026-10-28 回归现场: C 修复把 .js 拉进规则 b 的 label 校验，
        ⑩ 的架构节点 prompt 提到 collision.js/renderer.js 被误判
        '文件名未含 label' → 打回 2 次仍不过 → 整条降级单 agent。
        """
        script = """
export const meta = { name: "贪吃蛇", phases: [] }
export default async function () {
  const ctx = await $dag({
    架构设计: () => agent(
      `设计贪吃蛇游戏架构，模块包括 collision.js（碰撞检测）和 renderer.js（渲染）。
 用 write_file 将设计文档写入 ~/Desktop/snake_arch_design.md`,
      { label: "snake_arch" }
    ),
    碰撞模块: {
      depends: "架构设计",
      task: (ctx) => agent(
        `实现碰撞检测模块，写入 ~/Desktop/snake_game/src/collision.js`,
        { label: "collision" }
      ),
    },
    渲染模块: {
      depends: "架构设计",
      task: (ctx) => agent(
        `实现渲染模块，写入 ~/Desktop/snake_game/src/renderer.js`,
        { label: "renderer" }
      ),
    },
  })
  return ctx
}
"""
        v = lint_workflow_script(script)
        assert v == [], f"⑩ 模板合法 .js 模块被误杀（规则 b 对 .js 过严）: {v}"

    def test_real_snake_script_replayed_violates(self):
        """负向对照锚点: 真实 1793149936 脚本回放必须被新规则拦下。"""
        v = lint_workflow_script(_real_snake_script())
        assert v, "真实事故脚本回放未被拦截（新规则未生效）"

    def test_html_artifact_still_passes(self):
        script = """
export const meta = { name: "游戏", phases: [] }
export default async function () {
  return await agent(
    `整合为自包含 HTML，浏览器直接打开。写入 ~/Desktop/game_snake.html`,
    { label: "game" }
  )
}
"""
        v = lint_workflow_script(script)
        assert v == [], f".html 产物不应违规: {v}"

    def test_ten_dag_full_template_passes(self):
        """⑩ 完整 DAG（架构散文提 .js 模块名 + 模块写 .js + 集成写 .html）必须全过。

        run 1793155838 回归现场：C 修复把 .js/.html 拉进规则 b 后，
        ⑩ 的 collision.js / renderer.js / index.html 全被判"未含 label"，
        打回 2 次仍不过 → 整条 DAG 降级单 agent。豁免后必须放行。
        """
        script = """
export const meta = { name: "贪吃蛇", phases: [] }
export default async function () {
  const ctx = await $dag({
    arch: () => agent(
      `设计贪吃蛇架构，模块包括 collision.js（碰撞）与 renderer.js（渲染）。
 用 write_file 将设计文档写入 ~/Desktop/snake_arch_design.md`,
      { label: "snake_arch" }
    ),
    col: { depends: "arch", task: (c) => agent(
      `实现碰撞模块，写入 ~/Desktop/snake_game/src/collision.js`,
      { label: "collision" }) },
    ren: { depends: "arch", task: (c) => agent(
      `实现渲染模块，写入 ~/Desktop/snake_game/src/renderer.js`,
      { label: "renderer" }) },
    itg: { depends: ["col", "ren"], task: (c) => agent(
      `整合为浏览器直接打开的单文件，写入 ~/Desktop/snake_game/integration_game.html`,
      { label: "integration", isFinal: true }) },
  })
  return ctx["itg"]
}
"""
        v = lint_workflow_script(script)
        assert v == [], f"⑩ 完整 DAG 被拒收（规则 b 对 .js 模块过严回归）: {v}"

    def test_integration_html_without_label_still_rejected(self):
        """行为对照：普通 .html 产物仍受规则 b 约束，无 label 前缀 → 拒收。

        这是 2026-09-20 事故面（互写桌面 .html 报告被覆盖）的守卫。
        2026-10-28 迁移: 反例文件从 index.html 换成 snake_game.html ——
        index.html 作为标准 Web 入口名已被豁免（见 TestIndexHtmlEntryPoint），
        其余 .html 照旧必须带 label。
        """
        script = """
export const meta = { name: "游戏", phases: [] }
export default async function () {
  return await agent(
    `整合为浏览器直接打开的单文件，写入 ~/Desktop/snake_game/snake_game.html`,
    { label: "integration" }
  )
}
"""
        v = lint_workflow_script(script)
        assert v, "snake_game.html 不含 label 'integration' 仍应被规则 b 拒收"
        assert any("html" in x for x in v)

    def test_md_without_label_still_rejected(self):
        """文档类（.md）的 label 红线不动（2026-09-20 事故面）。"""
        script = """
export const meta = { name: "x", phases: [] }
export default async function () {
  return await agent(`把报告写入 ~/Desktop/final_report.md`, { label: "x" })
}
"""
        v = lint_workflow_script(script)
        assert v, ".md 文件名不含 label 仍应违规（文档红线不豁免）"


class TestLegacyLabelRulesNoRegression:
    """规则 a/b（label-in-name 对 .html/.md）不得回归。"""

    def test_html_filename_now_exempt_from_label(self):
        """行为对照（2026-10-28）：.html 仍受规则 b 约束（不豁免），
        只有 .js/.mjs 豁免。此用例锁死"html 文件名含 label 子串即通过"的正向行为。"""
        script = """
export const meta = { name: "x", phases: [] }
export default async function () {
  return await agent(`用 write_file 写入 ~/Desktop/report_final.html`, { label: "report" })
}
"""
        assert lint_workflow_script(script) == [], "html 文件名含 label 子串不应违规"

    def test_html_filename_with_label_passes(self):
        """report_final.html 含 label 'report'（子串归一匹配）→ 通过（锁旧规则 b 不误杀）。"""
        script = """
export const meta = { name: "x", phases: [] }
export default async function () {
  return await agent(`用 write_file 写入 ~/Desktop/report_final.html`, { label: "report" })
}
"""
        assert lint_workflow_script(script) == [], "文件名含 label 子串的 .html 不应违规"

    def test_md_with_label_passes(self):
        script = """
export const meta = { name: "x", phases: [] }
export default async function () {
  return await agent(`用 write_file 写入 ~/Desktop/report_final.md`, { label: "report_final" })
}
"""
        assert lint_workflow_script(script) == []


class TestIndexHtmlEntryPoint:
    """index.html 是 Web 交付的标准入口名，唯一产出者时豁免规则 b。

    2026-10-28 真机 (run 1793163541 ③ 计算器): 整合节点写 `/tmp/pat3/index.html`
    → 规则 b 判「文件名未包含任何 agent 的 label」→ 打回 2 次 → 整条 ③ DAG
    降级单 agent → 只交了 DESIGN.md，`index.html` 缺 → 任务失败。
    ⑨ 的 LLM 甚至为了绕红线，把 agent label 改成 "result" 迎合文件名，
    在脚本里写了 20 行自我辩论注释（红线污染了规划）。

    豁免边界: 只有**脚本里唯一一个** index.html/index.htm 产出者才豁免；
    两个节点都写 index.html（并行互相覆盖）仍然拒收 —— 那才是 2026-09-20 事故面。
    """

    def test_single_index_html_producer_exempt(self):
        script = """
export const meta = { name: "计算器", phases: [] }
export default async function () {
  const ctx = await $dag({
    design: () => agent(`设计架构，写入 /tmp/pat3/design_arch.md`, { label: "design" }),
    integrate: { depends: "design", task: (c) => agent(
      `整合为浏览器直接打开的单文件，写入 /tmp/pat3/index.html`,
      { label: "integrate", isFinal: true }) },
  })
  return ctx["integrate"]
}
"""
        v = lint_workflow_script(script)
        assert v == [], f"唯一 index.html 产出者不该被规则 b 拒收（③ 回归）: {v}"

    def test_two_index_html_producers_still_rejected(self):
        script = """
export const meta = { name: "x", phases: [] }
export default async function () {
  const a = await agent(`写 /tmp/pat3/index.html`, { label: "alpha" })
  const b = await agent(`写 /tmp/pat3/index.html`, { label: "beta" })
  return b
}
"""
        v = lint_workflow_script(script)
        assert v, "两个节点都写 index.html 会互相覆盖，必须继续拒收"

    def test_index_html_with_browser_ctx_is_fine(self):
        """index.html + 浏览器语境 → 规则 d 不误报（.html 本来就对）。"""
        script = """
export const meta = { name: "x", phases: [] }
export default async function () {
  return await agent(`整合为浏览器直接打开的单文件，写入 ~/Desktop/game/index.html`,
    { label: "integration", isFinal: true })
}
"""
        assert lint_workflow_script(script) == []


def test_guide_requires_output_path_for_every_agent():
    """⑧ run 1793187877 回归: 分析节点没写产物路径 → 子代理完成门判 missing_deliverable
    → 自称"上轮已完整交付" → 整条编排在第 1 个节点断掉。GUIDE 必须把这条写死。"""
    from core.multi_agent_v2.workflow.workflow_contract import WORKFLOW_CONTRACT_GUIDE

    g = WORKFLOW_CONTRACT_GUIDE
    assert "产物文件路径" in g, "GUIDE 必须要求每个 agent() 写明产物文件路径"
    assert "missing_deliverable" in g, "GUIDE 必须点明不落盘会被完成门判 missing_deliverable"
    assert "分析" in g and "不要写文件" in g, "GUIDE 必须点明分析节点同样要落盘 + 例外情形"
