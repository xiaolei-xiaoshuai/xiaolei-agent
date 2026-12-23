"""回归: 被 skip 的 DAG 节点也要进 agent_graph（不能让集成节点凭空消失）

## 现场 (run 1793803589 国际象棋, 2026-11-04 22:46)

脚本是 6 节点：
`chess_arch` → 并行 4 个（logic / render / ui / sound）→ `chess_index`（集成）。

跑完快照 `agent_graph.nodes` 只有 **5** 个 —— 集成节点 `chess_index` 因为上游
`chess_logic`/`chess_ui` 失败被 `$dag` 标成 skipped，但 skipped 分支只写了
`results[name] = null`、**没有往 `_agentCalls` 里登记**。用户打开协作图看到
"只有 5 个节点"，以为脚本根本只有 5 个，更看不出"集成那一步压根没跑"。

## 修法

skipped 分支补登记：`_agentCalls.push({label, status:'skipped', skipReason, ...})`，
并把它从 `completed` 计数里排除（否则「3 完成 / 2 失败」会变成「4 完成」骗人）、
计入「顶层不能报 success」。`partial` 增 `skipped` 字段，error 文案说明「未执行」。

守卫点：真 node 跑一条 a(失败) → b(depends a) 的 DAG，断言
  · b 出现在 agent_graph.nodes 里，status=skipped，skipReason 指向上游；
  · partial.total 含 b、partial.completed 不含 b、partial.skipped 有 b；
  · 正常链路不产生幽灵登记（skipped 只可能在跳过分支产生）。
"""
import asyncio

import pytest

from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow, WorkflowConfig

NODE = __import__("shutil").which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="需要 node")


def _run(script: str):
    return asyncio.run(ClaudeCodeWorkflow(WorkflowConfig(timeout=60)).run(script))


# 测试环境没有 LLM 后端，真 agent() 走 IPC 会挂；这里用一条手工登记模拟
# 「node_a 是一次真 agent() 调用且失败」，只为验「跳过登记 + 计数」这段逻辑。
_FAIL_UPSTREAM = """
export const meta = { name: "skip-graph", description: "", phases: [] };
export default async function() {
  globalThis._agentCalls.push({
    label: "node_a", prompt: "x", status: "failed",
    startTime: Date.now(), endTime: Date.now(), duration: 1,
  });
  const results = await $dag({
    a: { label: "node_a", task: async () => { throw new Error("boom"); } },
    b: {
      label: "node_b_skipped",
      depends: ["a"],
      task: async (ctx) => "should-not-run",
    },
  });
  return { results };
}
"""

_OK_CHAIN = """
export const meta = { name: "ok-chain", description: "", phases: [] };
export default async function() {
  const results = await $dag({
    a: { label: "a", task: async () => "A" },
    b: { label: "b", depends: ["a"], task: async (ctx) => "b:" + ctx["a"] },
  });
  return { results };
}
"""


def _nodes(wr):
    return ((wr.agent_graph or {}).get("nodes") or [])


@needs_node
def test_skipped_node_present_in_agent_graph():
    wr = _run(_FAIL_UPSTREAM)
    by_label = {n.get("label"): n for n in _nodes(wr)}
    assert "node_b_skipped" in by_label, (
        f"被 skip 的节点没进 agent_graph: {sorted(by_label)}"
    )
    assert by_label["node_b_skipped"]["status"] == "skipped"
    assert "a" in str(by_label["node_b_skipped"].get("skipReason", ""))


@needs_node
def test_skipped_node_not_counted_as_completed():
    wr = _run(_FAIL_UPSTREAM)
    partial = (wr.metadata or {}).get("partial") or {}
    assert partial.get("total") == 2
    assert partial.get("completed") == 0  # node_a 失败 + node_b 跳过
    assert partial.get("failed") == ["node_a"]
    assert partial.get("skipped") == ["node_b_skipped"]


@needs_node
def test_skipped_makes_top_level_fail():
    wr = _run(_FAIL_UPSTREAM)
    assert wr.success is False
    assert "node_b_skipped" in (wr.error or ""), wr.error
    assert "未执行" in (wr.error or "")


@needs_node
def test_normal_chain_no_phantom_skip_entry():
    """正常链路不该凭空多出 skipped 记录（只有跳过分支才登记 skipped）。"""
    wr = _run(_OK_CHAIN)
    nodes = _nodes(wr)
    assert [n.get("label") for n in nodes] == ["a", "b"], nodes
    assert all(n.get("status") == "done" for n in nodes), nodes
    assert wr.success is True


# ── 静态: 参考副本 bridge.mjs 必须同步（它不参与运行, 但别留陈旧语义） ──

def _reference_bridge() -> str:
    from pathlib import Path

    p = (Path(__file__).resolve().parents[2]
         / "core" / "multi_agent_v2" / "workflow" / "bridge.mjs")
    return p.read_text(encoding="utf-8")


def test_reference_bridge_registers_skipped_nodes():
    src = _reference_bridge()
    assert "const _registerNode" in src
    assert "'skipped', {" in src
    assert "skipReason: '上游未完成: '" in src
    assert "_skippedLabels" in src
    assert "skipped: _skippedLabels" in src

