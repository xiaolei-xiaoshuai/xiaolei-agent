# tests/regress/test_regress_js_dag_silent_node_loss.py
"""回归守卫: $dag 不许静默丢节点 —— 环 / 传递跳过 / 空结果三种"假成功"。

## 现场 (2026-10-31, node v26 实测 + `/orchestrate` 事故复盘)

`$dag` 旧实现只有一层"直接上游 failed → skipped"的判断, 并且把
`skipped` 当成**未定局**, 于是:

1. **传递跳过吞掉整棵子树**: a 失败 → b 被 skip → c/d 永远停在 pending,
   `results` 里连 key 都没有。实测输出 `{"results":{"a":null,"b":null}}`,
   `success=true`, `error=None` —— 4 个节点只回来 2 个, 用户看不出来。
2. **环静默返回**: a↔b 互相依赖 + 独立 c → 无错误、`results={"c":"C"}`、
   `success=true`。拓扑不收敛被当成"没有可跑的节点"直接 `return {}`。
3. **`{run, deps}` 形态**: LLM 把 `task` 写成 `run`, 建图不报错,
   跑起来才 TypeError, 又被 catch 成 failed → 下游静默 skip。

真机事故那一头（20:45 超级马里奥）是依赖名写错, 已在生成期用规则 f 拦;
但**运行期**这几种"编排放完了却少了节点"的静默路径仍在, 用户只看到
「编排完成但无结果」。

## 修法

- 跳过算"已定局"（`settled()` 含 skipped）, 失败继续向后传播, 下游全部
  以 `null` 出现在 results 里（名字可见, 不再消失）;
- 循环结束后仍有 pending → 抛明确错误（列出卡住的节点和它们的 depends）;
- 建图阶段就校验节点值是可调用 `task`, `{run,deps}` 直接报写法错误;
- `main()` 成功路径 output 为空（undefined/null/''/{}/[]）时补可诊断
  `error`（保留 `success: true`, 有的脚本靠副作用交付文件）。

## 坑 (本文件同时钉住)

真正跑的是 `js_workflow.py::_generate_node_bridge` 生成的桥,
`workflow/bridge.mjs` 只是参考副本 —— 2026-10-27 出现过只改副本、
真机仍跑旧桥的事故。这里两条链路都断言。
"""
import asyncio
import shutil
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_MJS = REPO_ROOT / "core" / "multi_agent_v2" / "workflow" / "bridge.mjs"

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="需要 node（workflow 运行本身就依赖它）")


@pytest.fixture(scope="module")
def runtime_bridge() -> str:
    """真正被执行的桥（f-string 渲染后）。"""
    from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow

    return ClaudeCodeWorkflow()._generate_node_bridge("/tmp/probe", args_json="undefined")


def _normalize_fstring(src: str) -> str:
    """生成桥是 f-string: JS 的 { } 被写成 {{ }}，这里还原成普通 JS。"""
    return src.replace("{{", "{").replace("}}", "}")


def _dag_block(bridge_src: str) -> str:
    """截取 $dag 函数体（到 pipeline() 之前的闭合）。"""
    src = _normalize_fstring(bridge_src)
    start = src.find("// ── $dag() — 声明式 DAG 图编排 ──")
    end = src.find("// ── pipeline()", start)
    assert start > 0 and end > start, "未定位到 $dag 生成块"
    return src[start:end]


def _run(script: str, timeout: int = 60):
    from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow, WorkflowConfig

    return asyncio.run(ClaudeCodeWorkflow(WorkflowConfig(timeout=timeout)).run(script))


# ══════════════════════════════════════════════════════════════════
# 静态: 两份桥必须都带三处修复
# ══════════════════════════════════════════════════════════════════


def test_runtime_bridge_is_valid_js(runtime_bridge, tmp_path):
    """渲染出的桥必须过 node 编译（模板转义写错会在这里炸）。"""
    p = tmp_path / "bridge.mjs"
    p.write_text(runtime_bridge, encoding="utf-8")
    import subprocess

    r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]


@pytest.mark.parametrize("source_name", ["runtime", "disk"])
def test_both_bridges_have_cycle_detection(source_name, runtime_bridge):
    """拓扑不收敛必须显式抛错，不能静默 return。"""
    src = _dag_block(runtime_bridge) if source_name == "runtime" else _dag_block(
        BRIDGE_MJS.read_text(encoding="utf-8")
    )
    assert "检测到循环依赖" in src, f"{source_name} 桥缺环检测"
    # 环检测必须在 while 收敛之后（否则早退/误报）
    assert src.index("while (ready.length > 0)") < src.index("检测到循环依赖")


@pytest.mark.parametrize("source_name", ["runtime", "disk"])
def test_both_bridges_treat_skipped_as_settled(source_name, runtime_bridge):
    """skipped 必须算已定局，否则下游永远 pending、从 results 里消失。"""
    src = _dag_block(runtime_bridge) if source_name == "runtime" else _dag_block(
        BRIDGE_MJS.read_text(encoding="utf-8")
    )
    assert "settled = s =>" in src, f"{source_name} 桥丢 settled() 判定"
    assert "'skipped'" in src, f"{source_name} 桥 settled() 未包含 skipped"
    # 跳过判断必须同时看 failed 和 skipped（旧版只看 failed）
    assert "graph[d].status === 'skipped'" in src, f"{source_name} 桥跳过传播只看 failed"


@pytest.mark.parametrize("source_name", ["runtime", "disk"])
def test_both_bridges_validate_callable_task(source_name, runtime_bridge):
    """{run, deps} 这类写法要在建图阶段报错，不能等跑起来 TypeError。"""
    src = _dag_block(runtime_bridge) if source_name == "runtime" else _dag_block(
        BRIDGE_MJS.read_text(encoding="utf-8")
    )
    assert "没有可调用的 task" in src, f"{source_name} 桥缺 task 可调用性校验"
    assert src.index("没有可调用的 task") < src.index("const inDegree")


@pytest.mark.parametrize("source_name", ["runtime", "disk"])
def test_both_bridges_report_empty_output(source_name, runtime_bridge):
    """成功但 output 为空要给出可诊断 error（否则上层只有「编排完成但无结果」）。."""
    src = _normalize_fstring(
        runtime_bridge if source_name == "runtime" else BRIDGE_MJS.read_text(encoding="utf-8")
    )
    assert "_isEmptyOutput" in src, f"{source_name} 桥缺空结果判定"
    assert "编排正常结束但没有任何返回结果" in src, f"{source_name} 桥缺空结果诊断文案"
    # 语义：bridge 源码里保留 success 判断变量，runtime 里 _partialFailed 为假时 success 为 true
    assert "success: resultSuccess" in src, f"{source_name} 桥缺 success 判断变量"
    start = src.index("const resultPayload")
    head = src[start: src.index("await writeFile(RESULT_FILE", start)]
    assert "error: resultError" in head, "空结果诊断没接到 result payload"


@pytest.mark.parametrize("source_name", ["runtime", "disk"])
def test_both_bridges_do_not_abort_on_advisory_error(source_name, runtime_bridge):
    """嵌套 workflow() 只在真失败时抛 —— 成功但带诊断 error 不能打断父编排。"""
    src = _normalize_fstring(
        runtime_bridge if source_name == "runtime" else BRIDGE_MJS.read_text(encoding="utf-8")
    )
    start = src.index("globalThis.workflow = async function")
    block = src[start: src.index("// ====", start)]
    assert "result.success !== true" in block, (
        f"{source_name} 桥的 workflow() 仍按 `if (result.error)` 抛错 → success=true 的诊断会把父编排打断"
    )


@pytest.mark.parametrize("source_name", ["runtime", "disk"])
def test_both_bridges_guard_json_stringify_loss(source_name, runtime_bridge):
    """顶层 return undefined 时不能靠 JSON.stringify 整段丢 output 键。"""
    src = _normalize_fstring(
        runtime_bridge if source_name == "runtime" else BRIDGE_MJS.read_text(encoding="utf-8")
    )
    assert "resultPayload.output === undefined" in src, (
        f"{source_name} 桥缺 JSON.stringify 丢 output 兜底"
    )


# ══════════════════════════════════════════════════════════════════
# 功能: 真 node 跑完整桥（task 是纯 JS，无 LLM/IPC）
# ══════════════════════════════════════════════════════════════════
# 2026-11-01 追加: 顶层 output undefined → JSON.stringify 丢键 的回归守卫
# （桥侧把 undefined 兜底成空字符串，Python 侧 WorkflowResult.output 是 ""）。

_CYCLE = """
export const meta = { name: "dag-cycle", description: "", phases: [] };
export default async function() {
  const results = await $dag({
    a: { depends: ["b"], task: async () => "A" },
    b: { depends: ["a"], task: async () => "B" },
    c: async () => "C",
  });
  return { ok: true, results };
}
"""

_TRANSITIVE_SKIP = """
export const meta = { name: "dag-transitive", description: "", phases: [] };
export default async function() {
  const results = await $dag({
    a: async () => { throw new Error("boom"); },
    b: { depends: ["a"], task: async () => "B" },
    c: { depends: ["b"], task: async () => "C" },
    d: { depends: ["c"], task: async () => "D" },
  });
  return { results };
}
"""

_RUN_DEPS = """
export const meta = { name: "dag-run-deps", description: "", phases: [] };
export default async function() {
  const results = await $dag({
    a: { run: async () => "A", deps: [] },
  });
  return { results };
}
"""

_EMPTY_OUTPUT = """
export const meta = { name: "dag-empty", description: "", phases: [] };
export default async function() {
  const ctx = {};
  return ctx["集成"];   // 节点 key 是中文名, label 才是别的 → 取到 undefined
}
"""


@needs_node
def test_cycle_raises_instead_of_returning_partial_silently():
    """环 → 明确错误（旧实现: success=True, results 只有独立节点 c）。"""
    wr = _run(_CYCLE)
    assert wr.success is False, "环必须让编排失败，不能假成功"
    err = str(wr.error or "")
    assert "循环依赖" in err, f"缺环检测文案: {err!r}"
    assert "a <- [b]" in err and "b <- [a]" in err, f"错误未列出卡住节点: {err!r}"


@needs_node
def test_skipped_propagates_to_every_downstream_node():
    """a 失败 → b/c/d 全部以 null 出现（名字可见），而不是整段消失。

    2026-11-05（批 4 修⑭）语义迁移：旧断言 `wr.success is True`（理由：「$dag 内部
    已 catch，编排本身应成功」）其实固化了「节点全挂但顶层报成功」这个假成功 ——
    它成立只是因为测试里没有真 agent()，`_agentCalls` 为空所以计数全是 0。
    现在 skipped / 直接抛错的节点都会登记进协作图，顶层如实报失败。
    测试未删，只改 success 断言并补失败可见性断言。
    """
    wr = _run(_TRANSITIVE_SKIP)
    assert wr.success is False, "上游失败 + 下游跳过 → 顶层必须报失败，不能假成功"
    results = (wr.output or {}).get("results") or {}
    assert set(results) == {"a", "b", "c", "d"}, f"节点从 results 里消失了: {results!r}"
    assert results["a"] is None  # 真实失败
    assert results["b"] is None and results["c"] is None and results["d"] is None


@needs_node
def test_run_deps_shape_rejected_at_graph_build():
    """{run, deps} 是 LLM 常见笔误，必须在建图阶段报写法错误。"""
    wr = _run(_RUN_DEPS)
    assert wr.success is False
    err = str(wr.error or "")
    assert "没有可调用的 task" in err, f"错误未指出写法: {err!r}"
    assert "task" in err and "depends" in err, f"错误未给出正确写法: {err!r}"


@needs_node
def test_empty_output_carries_diagnosable_error():
    """成功但无返回结果 → 保留 success, 但 error 要说明原因。

    2026-11-01: 桥侧已把 undefined output 兜底成空字符串，Python 侧
    WorkflowResult.output 是 ""（不再是 None），诊断文案不变。
    """
    wr = _run(_EMPTY_OUTPUT)
    assert wr.success is True, "副作用交付型脚本不该被误判失败"
    assert wr.output == "", f"空结果兜底应是空字符串: {wr.output!r}"
    err = str(wr.error or "")
    assert "没有任何返回结果" in err, f"空结果没有可诊断原因: {err!r}"
    assert "ctx" in err, f"诊断未提到最常见成因（ctx 键名）: {err!r}"


@needs_node
def test_normal_output_has_no_spurious_error():
    """正常有产出的编排不能被空结果诊断误伤。"""
    wr = _run(
        """
export const meta = { name: "dag-normal", description: "", phases: [] };
export default async function() {
  const results = await $dag({ a: async () => "A" });
  return { results };
}
"""
    )
    assert wr.success is True
    assert (wr.output or {}).get("results") == {"a": "A"}
    assert not wr.error, f"正常结果被误报 error: {wr.error!r}"
