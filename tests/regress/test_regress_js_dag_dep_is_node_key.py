"""回归守卫: $dag 的 depends 必须是节点 key，不能写 agent 的 label。

根因（2026-10-31 真机 `/orchestrate 在桌面写一个超级马里奥游戏`，
run `workflow_runs/小雷/1793450788_unknown.json`）:

  LLM 照 ⑩ 模板生成 DAG，却把 agent 的 label 换成了英文
  （arch_design / game_engine / render_ui …），节点 key 仍是中文
  （架构设计 / 游戏引擎 / 渲染与UI …），于是 `depends` 与 `${ctx[...]}` 全引用 label：

      const ctx = await $dag({
        架构设计: () => agent(`…`, { label: "arch_design" }),      // key=架构设计, label=arch_design
        游戏引擎: { depends: ["arch_design"], task: … },          // ← 引用 label
      })

  `$dag` 建图阶段 `graph["arch_design"]` 不存在 → 抛
  `unknown dependency "arch_design" (node "游戏引擎")` → **0 个 agent 跑起来**，
  整条编排 0.17s 归零，用户只看到「编排完成但无结果」。

修法: `workflow_contract._dag_dep_label_confusion`（规则 f）在**生成期**静态打回 ——
dep 不在节点 key 里、但确实是本脚本某个 `label: "..."` → 违规，走既有「打回重生成
（最多 2 次）→ 仍不合规降级固定单 agent 模板」路径，不再等 Node 里炸掉。

只报高置信混淆（dep 恰好等于某个 label）；引用外部/动态节点的未知 dep 不报，
保留 `$dag` 运行期的明确报错，宁缺勿误杀。
"""
import json
import os

from core.multi_agent_v2.workflow.workflow_contract import (
    lint_workflow_script,
    violations_to_feedback,
)

# 真机事故脚本（字段逐字取自 1793450788_unknown.json 的 script；快照缺失时用这份）
_MARIO_INCIDENT = """
export const meta = {
  name: "超级马里奥游戏开发",
  phases: [
    { title: "架构设计", detail: "设计游戏架构和模块划分" },
    { title: "并行开发", detail: "并行实现各游戏模块" },
  ],
}

export default async function () {
  const ctx = await $dag({
    // ⚠️ 只写设计文档，不写任何代码
    架构设计: () => agent(
      `设计超级马里奥游戏的完整架构。
用 write_file 写入 ~/Desktop/mario_game/arch_design.md，只写设计不要写代码。`,
      { label: "arch_design", agentType: "Coder", timeout: 120 }
    ),

    // ── 每个模块写自己的文件，所有文件都在同一个目录 ──
    游戏引擎: {
      depends: ["arch_design"],
      task: (ctx) => agent(
        `用 write_file 实现游戏引擎模块，写入 ~/Desktop/mario_game/src/engine.js
参考设计摘要：${ctx["arch_design"]}`,
        { label: "game_engine", agentType: "Coder", timeout: 180 }
      ),
    },
    游戏对象: {
      depends: ["arch_design"],
      task: (ctx) => agent(
        `用 write_file 实现所有游戏对象，写入 ~/Desktop/mario_game/src/objects.js`,
        { label: "game_objects", agentType: "Coder", timeout: 180 }
      ),
    },

    // ── 集成 agent 读同一个目录下的所有模块文件，路径必须一致 ──
    集成: {
      depends: ["game_engine", "game_objects"],
      task: (ctx) => agent(
        `直接用 write_file 创建 ~/Desktop/mario_game/integration_test.html`,
        { label: "integration_test", isFinal: true, agentType: "Coder", timeout: 300 }
      ),
    },
  })

  return ctx["integration_test"]
}
"""


def _incident_script() -> str:
    """优先用真机快照（有则逐字回放），缺失时用内嵌副本。"""
    snap = os.path.expanduser(
        "~/.xiaolei/workflow_runs/小雷/1793450788_unknown.json"
    )
    try:
        if os.path.exists(snap):
            d = json.load(open(snap, encoding="utf-8"))
            if d.get("script"):
                return d["script"]
    except Exception:
        pass
    return _MARIO_INCIDENT


class TestDagDepMustBeNodeKey:
    def test_incident_script_rejected(self):
        """真机事故脚本必须在生成期被拒（否则又会 0 agent 归零）。"""
        v = lint_workflow_script(_incident_script())
        assert v, "depends 写 agent label 的脚本未被拒 → 又会在 $dag 里 0 agent 炸掉"
        joined = "\n".join(v)
        assert "arch_design" in joined, f"违规文本要点名写错的 dep: {v}"
        assert "游戏引擎" in joined or "架构设计" in joined, (
            f"违规文本要让 LLM 看见节点名与 dep 的关系: {v}"
        )
        assert "节点 key" in joined or "节点名" in joined, f"违规文本要说清规则: {v}"

    def test_violation_lists_real_node_keys(self):
        """反馈里必须列出本 DAG 真实节点名，LLM 才知道该改成什么。"""
        v = lint_workflow_script(_incident_script())
        joined = "\n".join(v)
        for key in ("架构设计", "游戏引擎", "游戏对象", "集成"):
            assert key in joined, f"违规文本没列出节点 key {key}: {v}"

    def test_compliant_dag_passes(self):
        """depends / ctx 全用节点 key（⑩ 模板原形态）→ 不违规。"""
        script = """
export default async function () {
  const ctx = await $dag({
    架构设计: () => agent(`设计架构，写入 ~/Desktop/snake_arch_design.md`, { label: "arch_design" }),
    游戏引擎: { depends: "架构设计", task: (ctx) => agent(
      `实现引擎 ${ctx["架构设计"]}`, { label: "game_engine" }) },
    集成: { depends: ["游戏引擎"], task: (ctx) => agent(
      `整合成 ~/Desktop/snake_game/index.html`, { label: "integration" }) },
  })
  return ctx["集成"]
}
"""
        assert lint_workflow_script(script) == []

    def test_dep_equals_label_and_key_passes(self):
        """label 与节点 key 同名（模板默认形态）→ 不违规。"""
        script = """
export default async function () {
  const ctx = await $dag({
    design: () => agent(`设计，写入 ~/Desktop/design_arch.md`, { label: "design" }),
    engine: { depends: "design", task: (ctx) => agent(
      `引擎 ${ctx["design"]}`, { label: "engine" }) },
  })
  return ctx["engine"]
}
"""
        assert lint_workflow_script(script) == []

    def test_unknown_dep_not_a_label_is_not_reported(self):
        """引用外部/动态节点（又不是 label）不报 —— 交给 $dag 运行期的明确报错。"""
        script = """
export default async function () {
  const ctx = await $dag({
    a: () => agent(`写 ~/Desktop/alpha_report.md`, { label: "alpha" }),
    b: { depends: ["external_node"], task: () => agent(
      `写 ~/Desktop/beta_page.html`, { label: "beta" }) },
  })
  return ctx["b"]
}
"""
        v = lint_workflow_script(script)
        assert not any("depends" in x for x in v), f"非 label 的未知 dep 被误报: {v}"

    def test_depends_text_inside_prompt_is_not_code(self):
        """prompt 正文里讲 'depends: [\"arch_design\"]' 不算脚本代码 → 不误报。"""
        script = """
export default async function () {
  const ctx = await $dag({
    架构设计: () => agent(
      `写说明文档 ~/Desktop/arch_design.md，正文里提到 depends: ["arch_design"] 是反例。`,
      { label: "arch_design" }),
    集成: { depends: ["架构设计"], task: (ctx) => agent(
      `整合成 ~/Desktop/game_page.html`, { label: "integration" }) },
  })
  return ctx["集成"]
}
"""
        v = lint_workflow_script(script)
        assert not any("depends" in x for x in v), f"prompt 正文里的 depends 被当成代码: {v}"

    def test_dynamic_nodes_object_fails_open(self):
        """`$dag(nodes)` 变量形态静态不可判 → 不报（宁缺勿误杀）。"""
        script = """
export default async function () {
  const nodes = { a: () => agent(`写 ~/Desktop/alpha_report.md`, { label: "alpha" }) }
  const ctx = await $dag(nodes)
  return ctx
}
"""
        assert lint_workflow_script(script) == []

    def test_comment_between_nodes_does_not_hide_keys(self):
        """节点之间的 // 注释不能让解析漏掉后面的节点 key（否则反馈里缺节点名）。"""
        script = """
export default async function () {
  const ctx = await $dag({
    // 设计节点
    arch: () => agent(`写 ~/Desktop/arch_design.md`, { label: "arch_design" }),
    // ── 实现节点 ──
    engine: { depends: ["arch_design"], task: (ctx) => agent(
      `写 ~/Desktop/engine_game.js`, { label: "game_engine" }) },
  })
  return ctx["engine"]
}
"""
        v = lint_workflow_script(script)
        joined = "\n".join(v)
        assert "arch" in joined and "engine" in joined, (
            f"注释后的节点 key 没被解析出来: {v}"
        )

    def test_feedback_tells_llm_the_dag_rule(self):
        """打回反馈要明确写出 $dag 红线，LLM 才知道怎么改。"""
        fb = violations_to_feedback(lint_workflow_script(_incident_script()))
        assert "$dag" in fb and "节点名" in fb, f"反馈缺 $dag 规则: {fb[:400]}"

    def test_deps_typo_rejected_at_generation(self):
        """字段名写成 deps（$dag 只认 depends）→ 生成期拒收，别等运行期静默丢边。

        2026-10-31 真机 Super Mario run 1793454431: 全部节点写 `deps: [...]`，
        依赖边被静默忽略 → 下游 ctx 全空 → 5/6 节点失败。
        """
        script = """
export default async function () {
  const ctx = await $dag({
    arch_design: () => agent(`设计架构，写入 ~/Desktop/mario_arch_design.md`, { label: "arch_design" }),
    engine: { deps: ["arch_design"], task: (ctx) => agent(
      `实现引擎 ${ctx["arch_design"]}`, { label: "game_engine" }) },
    集成: { deps: ["engine"], task: (ctx) => agent(
      `整合成 ~/Desktop/mario_game/index.html`, { label: "integration" }) },
  })
  return ctx["集成"]
}
"""
        v = lint_workflow_script(script)
        joined = "\n".join(v)
        assert "deps" in joined, f"deps 拼写错误未被拒收: {v}"
        assert "depends" in joined, f"反馈要提示正确拼写 depends: {v}"


class TestGenerationGateWired:
    """生成期接线: 事故脚本必须触发打回重生成，而不是直接丢给 Node。"""

    class _FakeRouter:
        def __init__(self, script: str):
            self._script = script
            self.prompts = []

        async def chat(self, messages, temperature=0.7, max_tokens=4096, **_):
            self.prompts.append(messages[-1]["content"])
            return self._script

        def is_available(self):
            return True

        def get_model(self):
            return "test-model"

        async def simple_chat(self, *_a, **_k):
            return "⑩"

    @staticmethod
    def _handler():
        from unittest.mock import MagicMock

        from cli.handlers.chat_handler import ChatHandler

        h = ChatHandler.__new__(ChatHandler)  # 跳过 __init__ 依赖
        h.cli = MagicMock()
        h._forced_pattern = ""
        h._last_workflow_reject_reason = ""
        h._prompt_template = "task: {{task}}"
        return h

    def test_incident_script_is_rejected_with_feedback_and_retried(self, monkeypatch):
        import asyncio

        h = self._handler()
        router = self._FakeRouter(_incident_script())
        monkeypatch.setattr(
            "core.engine.llm_backend.get_llm_router", lambda: router
        )

        result = asyncio.run(h._llm_write_workflow("在桌面写一个超级马里奥游戏"))

        assert result == "", "一直是错脚本时不能放行（放行就等于 0 agent 归零）"
        assert len(router.prompts) >= 2, (
            f"必须打回重生成（实际只调了 {len(router.prompts)} 次 LLM）"
        )
        retry_prompt = router.prompts[1]
        assert "arch_design" in retry_prompt, (
            "打回反馈必须点名写错的 dep，LLM 才知道改哪里"
        )
        assert "节点 key" in retry_prompt or "节点名" in retry_prompt, (
            f"打回反馈必须讲清 depends 用节点 key: {retry_prompt[-500:]}"
        )
        assert "arch_design" in h._last_workflow_reject_reason, (
            f"降级文案要能看出拒收原因: {h._last_workflow_reject_reason!r}"
        )
