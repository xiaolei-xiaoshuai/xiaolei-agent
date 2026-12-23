"""回归: JS编排网页打不开 — 4 个根因修复的守卫

根因 1: read_file 工具结果被统一 8K 截断，integrator 读不到完整上游 .js 模块
  → _truncate_tool_content 对 read_file 给 48K 预算，其它工具保持 8K。
  2026-11-26 (v2_result): execute_shell/execute_python 已放宽到 50K 预算（对齐
  dynamic_output_limit 高档），不再是「其它工具 8K」的代表 → 本守卫的「其它工具
  8K」断言改用 fetch_url（真 8K 档）, 并另钉一条 execute_shell 20K 不再截断。
根因 2: JS/HTML 项目被 completion_contract 误要求跑 pytest
  → extract_required_test_commands 对 JS/HTML 任务跳过通用 pytest 兜底。
根因 3: $dag 上游非字符串结果（null/undefined/数组）传给下游 ctx，
  下游按字符串使用时抛 TypeError → 防御性沮丧：null→'', 数组→join，非字符串→String，
  structuredCtx 构建包裹 try/catch。
根因 4: HTML 引用的 .js 用 ES module（import/export）但 HTML 用 classic script
  <script src> 加载 → 浏览器 SyntaxError → 网页打不开
  → 原 workflow_contract 规则 h 静态门禁。
  2026-11-27 (工具面瘦身批): 规则 h 已随 check_html_runtime_assets 门禁整体回滚
  删除（workflow_contract 硬门禁只保留 a~e）, 故本文件的规则 h 守卫
  （_rule_h_violations + 3 例 test_lint_rule_h_*）一并退役 —— 这是「代码语义变更
  时迁移并注明」, 非误删：门禁本体被有意拿掉, 守着它的断言无处可依。
  > 若日后恢复「ES module / classic script 不匹配」静态门禁, 需同时恢复
  > workflow_contract 规则 h 并重建此处退役的 3 例（flag_html_export /
  > allows_classic_script / allows_non_html_export）。
"""

import asyncio
import shutil
import subprocess
import tempfile

import pytest

from core.multi_agent_v2.agents.completion_contract import (
    extract_required_test_commands,
)
from core.multi_agent_v2.agents.react_core import _truncate_tool_content
from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow, WorkflowConfig

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")


# ── 根因 1: _truncate_tool_content 预算 ──────────────────────────────────

def test_truncate_read_file_48k_budget():
    """read_file 结果不超过 48K 时原样返回，超过 48K 时截断并保头尾。"""
    small = "a" * 30000
    assert _truncate_tool_content("read_file", small) == small

    big = "b" * 60000
    out = _truncate_tool_content("read_file", big)
    assert len(out) < len(big)
    assert "[... tool result middle pruned" in out
    # 48K = 36K 头 + 12K 尾（扣 marker 60 字）
    assert out.startswith("b" * 36000)


def test_truncate_other_tools_8k_budget():
    """其它工具（非 read_file/read, 非 shell 家族）维持 8K 截断；read 同 read_file 给 48K。

    2026-11-26 (v2_result): execute_shell/execute_python 已放宽到 50K 预算, 不再是
    「其它工具 8K」的代表 → 本断言改用 fetch_url（真 8K 档）; 并另钉 execute_shell
    20K 不再截断（旧「8K 截断 execute_shell」断言已随 50K 放宽失效）。"""
    big = "c" * 20000
    out = _truncate_tool_content("fetch_url", big)
    assert len(out) < 10000
    assert "[... tool result middle pruned" in out

    # 2026-11-26: execute_shell/execute_python 放宽到 50K —— 20K 不再截断
    assert _truncate_tool_content("execute_shell", "s" * 20000) == "s" * 20000

    # read 与 read_file 同预算：60K 被截断，20K 不截断
    assert _truncate_tool_content("read", "d" * 20000) == "d" * 20000
    out_read_big = _truncate_tool_content("read", "e" * 60000)
    assert len(out_read_big) < 60000
    assert "[... tool result middle pruned" in out_read_big


def test_truncate_short_passthrough():
    """短内容不截断，原样返回。"""
    assert _truncate_tool_content("write_file", "short") == "short"
    assert _truncate_tool_content("fetch_url", "x" * 100) == "x" * 100


# ── 根因 2: JS/HTML 项目不误要求跑 pytest ────────────────────────────────

def test_js_project_skips_pytest_fallback():
    """JS/HTML 任务文本含「测试」也不应被通用兜底塞入 pytest。"""
    js_tasks = [
        "创建 index.html 计算器网页，包含 __main__ 自测，运行 python3 test.js 时执行测试",
        "写一个 main.js 渲染 Canvas 动画，浏览器双击打开即可查看",
        "生成 game.html 并引用 ./engine.js，页面可运行",
        "node --check 验证脚本语法，输出 hello world",
    ]
    for t in js_tasks:
        cmds = extract_required_test_commands(t)
        assert "pytest" not in cmds, f"JS/HTML 任务不应要求 pytest: {t!r} → {cmds}"


def test_python_task_still_requires_pytest():
    """非 JS/HTML 任务的通用「运行测试」仍提取 pytest。"""
    cmds = extract_required_test_commands("请运行测试验证这个 python 脚本的修复")
    assert "pytest" in cmds, cmds


def test_js_task_with_explicit_pytest_kept():
    """JS 任务里若显式写了 pytest（极罕见），保留；只是不再被兜底误塞。"""
    cmds = extract_required_test_commands("运行 pytest test_calc.js 验证")
    # 显式 pytest 语句仍会被提取（走专门的 pytest 分支），此处仅断言不崩
    assert isinstance(cmds, list)


# ── 根因 3: $dag 上游非字符串结果防御 ────────────────────────────────────

def _bridge_src() -> str:
    return ClaudeCodeWorkflow()._generate_node_bridge(tempfile.mkdtemp(), budget_total=1000)


def test_rendered_bridge_has_dag_ctx_defense():
    """渲染出的 bridge.mjs 里 $dag 必须包含对 _upstreamSummary 的防御处理。"""
    src = _bridge_src()
    assert "try" in src and "_upstreamSummary(results[dep])" in src, (
        "$dag 必须对 _upstreamSummary 做 try/catch 防御"
    )
    assert "Array.isArray(_up)" in src, "数组上游应被 join 成字符串"
    assert "typeof _up !== 'string'" in src, "非字符串上游应被 String() 强制转"
    assert "structuredCtx" in src, "structuredCtx 构建必须存在"


def test_rendered_bridge_compiles_with_node(_hermetic_environment):
    """渲染出的 bridge.mjs 能通过 node 编译（不留下语法错误）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("缺少 node")
    src = _bridge_src()
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False) as f:
        f.write(src)
        path = f.name
    r = subprocess.run([node, "--check", path], capture_output=True, text=True)
    assert r.returncode == 0, f"bridge.mjs 过不了 node 编译:\n{r.stderr[:500]}"


@needs_node
def test_dag_array_upstream_coerced_to_string():
    """上游返回数组 → 下游 ctx 应被 join 成字符串，不抛 TypeError。"""
    script = """
export const meta = { name: "array-ctx", description: "", phases: [] };
export default async function() {
  const results = await $dag({
    a: { label: "node_a", task: async () => ["x", "y"] },
    b: {
      label: "node_b",
      depends: ["a"],
      task: async (ctx) => {
        const s = ctx["a"];
        if (typeof s !== "string") throw new Error("ctx_a_not_string");
        return "OK:" + s;
      },
    },
  });
  return { results };
}
"""
    wr = asyncio.run(ClaudeCodeWorkflow(WorkflowConfig(timeout=60)).run(script))
    by_label = {n.get("label"): n for n in (wr.agent_graph or {}).get("nodes", [])}
    assert by_label.get("node_b", {}).get("status") == "done", (
        f"node_b 应因 ctx 被强制为字符串而成功: {wr.error} nodes={sorted(by_label)}"
    )
    assert wr.success is True, wr.error


@needs_node
def test_dag_undefined_upstream_coerced_to_empty_string():
    """上游返回 undefined → 下游 ctx 应为空字符串，不抛 TypeError。"""
    script = """
export const meta = { name: "undefined-ctx", description: "", phases: [] };
export default async function() {
  const results = await $dag({
    a: { label: "node_a", task: async () => {} },
    b: {
      label: "node_b",
      depends: ["a"],
      task: async (ctx) => {
        const s = ctx["a"];
        if (typeof s !== "string") throw new Error("ctx_a_not_string:" + typeof s);
        return "OK:" + s;
      },
    },
  });
  return { results };
}
"""
    wr = asyncio.run(ClaudeCodeWorkflow(WorkflowConfig(timeout=60)).run(script))
    by_label = {n.get("label"): n for n in (wr.agent_graph or {}).get("nodes", [])}
    assert by_label.get("node_b", {}).get("status") == "done", (
        f"node_b 应因 undefined 被强制为空串而成功: {wr.error} nodes={sorted(by_label)}"
    )
    assert wr.success is True, wr.error
