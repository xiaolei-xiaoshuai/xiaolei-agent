"""回归守卫: $dag 下游 ctx 同时保留节点 key 和 label 两套键。

来源: 2026-11-01 用户要求补上遗留项「ctx["<label>"] 与节点 key 混用，
生成期只有文案提醒、没有运行期别名」。

21:47 Super Mario 现场: 下游节点写 `Reference the design summary:
${ctx["arch_design"]}`，但 DAG 节点 key 是 `arch_design`，agent label 也是
`arch_design`（LLM 恰好 label=key），所以这次没炸。更常见的炸法是：
key=`架构设计`、label=`arch_design`，下游写 `ctx["arch_design"]` → undefined。

修法: 建图时收集每个节点 `spec.label`，ctx 同时写入 key + label 两套键；
下游写哪个都能取到。生成期 lint 仍拦（规则 f），这里是运行期兜底。
"""
import asyncio
from pathlib import Path

import pytest

from core.multi_agent_v2.workflow.js_workflow import (
    ClaudeCodeWorkflow,
    WorkflowConfig,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_MJS = REPO_ROOT / "core" / "multi_agent_v2" / "workflow" / "bridge.mjs"

NODE = __import__("shutil").which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="需要 node")


@pytest.fixture(scope="module")
def runtime_bridge() -> str:
    return ClaudeCodeWorkflow()._generate_node_bridge("/tmp/probe", args_json="undefined")


def _normalize_fstring(src: str) -> str:
    return src.replace("{{", "{").replace("}}", "}")


def _run(script: str, timeout: int = 60):
    return asyncio.run(ClaudeCodeWorkflow(WorkflowConfig(timeout=timeout)).run(script))


# ── 静态: 两份桥都带 label 别名 ──────────────────────────────────────


@pytest.mark.parametrize("source_name", ["runtime", "disk"])
def test_both_bridges_carry_node_label(source_name, runtime_bridge):
    src = _normalize_fstring(
        runtime_bridge if source_name == "runtime" else BRIDGE_MJS.read_text(encoding="utf-8")
    )
    assert "spec.label || name" in src, f"{source_name} 桥建图未收集 label"
    assert "graph[dep].label" in src, f"{source_name} 桥 ctx 未写 label 别名键"


@pytest.mark.parametrize("source_name", ["runtime", "disk"])
def test_both_bridges_label_only_when_differs(source_name, runtime_bridge):
    """label 等于 key 时不重复写，避免覆盖上游同名键。"""
    src = _normalize_fstring(
        runtime_bridge if source_name == "runtime" else BRIDGE_MJS.read_text(encoding="utf-8")
    )
    assert "nodeLabel !== dep" in src, f"{source_name} 桥缺 label==key 去重判断"


# ── 功能: 真 node 跑 ──────────────────────────────────────────────

_LABEL_MIX = """
export const meta = { name: "label-mix", description: "", phases: [] };
export default async function() {
  const results = await $dag({
    archDesign: {
      label: "arch_design",
      task: async () => "design-summary",
    },
    engine: {
      label: "engine_impl",
      depends: ["archDesign"],
      task: async (ctx) => {
        // 故意写 label 而不是 key，验证别名生效
        return "engine:" + ctx["arch_design"];
      },
    },
  });
  return { results };
}
"""


@needs_node
def test_ctx_label_alias_resolves_at_runtime():
    """下游写 ctx[\"<label>\"] 也能取到上游结果（key 与 label 不一致时）。"""
    wr = _run(_LABEL_MIX)
    assert wr.success, f"label 别名场景不该失败: {wr.error!r}"
    results = (wr.output or {}).get("results") or {}
    assert results.get("archDesign") == "design-summary"
    assert results.get("engine") == "engine:design-summary", (
        f"ctx[\\\"arch_design\\\"] 没解析到 archDesign 的结果: {results!r}"
    )


_NEVER_KEY = """
export const meta = { name: "label-only", description: "", phases: [] };
export default async function() {
  const results = await $dag({
    arch: { label: "arch", task: async () => "A" },
    b: {
      depends: ["arch"],
      task: async (ctx) => "b:" + (ctx["arch"] ?? "MISSING"),
    },
  });
  return { results };
}
"""


@needs_node
def test_label_equal_key_still_works():
    """label 恰好等于 key（21:47 现场写法）仍正常。"""
    wr = _run(_NEVER_KEY)
    assert wr.success is True
    results = (wr.output or {}).get("results") or {}
    assert results.get("b") == "b:A", f"label=key 场景结果异常: {results!r}"
