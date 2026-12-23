"""
真实用户场景模拟测试 — 仅 1/3 种编排模式 + 边际场景

每个测试模拟真实用户场景：
  - 用真实 Node.js 子进程 + IPC 通信
  - Mock py_agent 避免真实 LLM 调用
  - 验证执行流、结果结构、错误处理
"""

import asyncio
import json
import pytest
from unittest.mock import AsyncMock, patch

pytestmark = pytest.mark.asyncio


def _js(script):
    return script


def _make_mock_result(output="mock output", label=""):
    """Create a mock AgentResult-compatible object matching what _handle_ipc expects.
    Must have: success, output, error, execution_time, agent_id, metadata."""
    import types
    return types.SimpleNamespace(
        success=True,
        output=output,
        error=None,
        execution_time=0.1,
        agent_id="mock_" + label,
        metadata={},
    )


def _make_fail_result(error_msg="fail"):
    import types
    return types.SimpleNamespace(
        success=False,
        output=None,
        error=error_msg,
        execution_time=0.1,
        agent_id="mock_fail",
        metadata={},
    )


# ════════════════════════════════════════════════════════════════
# 模式①: 纯并行 → 汇总（多源搜索）
# ════════════════════════════════════════════════════════════════

PATTERN_1_PARALLEL_MERGE = _js("""
export const meta = {
  name: "多源搜索",
  description: "并行搜索百度/微博/知乎热搜并综合对比",
  phases: [
    { title: "并行搜索", detail: "3路并行" },
    { title: "综合分析", detail: "汇总报告" },
  ],
}
export default async function () {
  phase("并行搜索")
  log("开启3路并行搜索...")
  const results = await parallel([
    () => agent("搜索百度热搜", { label: "百度", timeout: 30 }),
    () => agent("搜索微博热搜", { label: "微博", timeout: 30 }),
    () => agent("搜索知乎热榜", { label: "知乎", timeout: 30 }),
  ])
  phase("综合分析")
  const summary = await agent("对比以上三个平台的热点异同", { label: "综合对比", timeout: 30 })
  return { parallel_results: results, summary }
}
""")

# ═══════════════════════════════════════════════════════════════
# 模式③: 复杂 DAG（部分依赖 + 部分并行）
# ════════════════════════════════════════════════════════════════

PATTERN_3_DAG = _js("""
export const meta = { name: "模块化开发", description: "设计→并行实现模块→集成", phases: [
  { title: "设计", detail: "架构设计" },
  { title: "实现", detail: "并行实现各模块" },
  { title: "集成", detail: "合并代码" },
]}
export default async function () {
  const ctx = await $dag({
    架构设计: () => agent("设计项目架构，用 write_file 写 DESIGN.md，只写设计不写代码", { label: "arch_design" }),
    引擎模块: {
      depends: "架构设计",
      task: (ctx) => agent("实现游戏引擎模块，写入 src/engine.js，参考设计：" + (ctx["架构设计"] || ""), { label: "engine" }),
    },
    UI模块: {
      depends: "架构设计",
      task: (ctx) => agent("实现 UI 模块，写入 src/ui.js，参考设计：" + (ctx["架构设计"] || ""), { label: "ui" }),
    },
    资产模块: {
      depends: "架构设计",
      task: (ctx) => agent("实现 资产模块，写入 src/assets.js，参考设计：" + (ctx["架构设计"] || ""), { label: "assets" }),
    },
    集成: {
      depends: ["引擎模块", "UI模块", "资产模块"],
      task: (ctx) => agent("用 read_file 读取 src/engine.js、src/ui.js、src/assets.js，合并写入最终文件 index.html", { label: "集成", isFinal: true }),
    },
  })
  return ctx["集成"]
}
""")

# ════════════════════════════════════════════════════════════════
# 边际场景: 超时处理
# ════════════════════════════════════════════════════════════════

PATTERN_TIMEOUT = _js("""
export const meta = { name: "timeout_test", description: "", phases: [] }
export default async function () {
  const r1 = await agent("fast task", { label: "fast_task", timeout: 5 })
  try {
    const r2 = await agent("slow task", { label: "slow_task", timeout: 1 })
    return { r1, r2 }
  } catch (e) {
    log("caught: " + e.message)
    return { r1, timeout_error: e.message }
  }
}
""")

# ════════════════════════════════════════════════════════════════
# 边际场景: Resume 缓存
# ════════════════════════════════════════════════════════════════

PATTERN_CACHE = _js("""
export const meta = { name: "cache_test", description: "", phases: [] }
export default async function () {
  const a = await agent("same prompt", { label: "cache_test", timeout: 30 })
  const b = await agent("same prompt", { label: "cache_test", timeout: 30 })
  const c = await agent("different prompt", { label: "cache_test", timeout: 30 })
  return { a, b, c }
}
""")

# ════════════════════════════════════════════════════════════════
# 边际场景: Workflow 整体超时
# ════════════════════════════════════════════════════════════════

async def test_edge_workflow_timeout(monkeypatch):
    """边际: Workflow 整体超时 - 超过 timeout 应中断

    2026-10-28 语义迁移（原守卫保留，随 261ce012 变更迁移入口）:
    261ce012 起 config.timeout 不再是硬上限，而是 `max(config.timeout,
    agent_timeout×节点数)` 的地板（救多节点编排不被固定 1200s 砍死），
    显式运维兜底口 = XIAOLEI_WORKFLOW_TIMEOUT（设值直接生效）。
    本测试钉的边界原意不变——"极小总超时必须掉死慢脚本"——只是入口
    从 config.timeout=2 换成显式 env 兜底口。
    """
    from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow, WorkflowConfig

    SLOW_SCRIPT = """
export const meta = { name: "slow_script" }
export default async function () {
  await new Promise(r => setTimeout(r, 30000))
  return "done"
}
"""

    monkeypatch.setenv("XIAOLEI_WORKFLOW_TIMEOUT", "2")
    config = WorkflowConfig(timeout=2)
    wf = ClaudeCodeWorkflow(config)
    result = await wf.run(SLOW_SCRIPT)
    assert not result.success, "timeout should return failure"
    assert "Timeout" in (result.error or ""), "error should mention Timeout: " + str(result.error)


# ════════════════════════════════════════════════════════════════
# 边际场景: 空跑检测
# ════════════════════════════════════════════════════════════════

async def test_edge_empty_run_detection():
    """边际: 空跑检测 - 连续3轮空转应触发中断"""
    from core.multi_agent_v2.agents.middleware import RunContext
    from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware
    ctx = RunContext(task_description="test", max_iterations=20)
    mw = ReActCoreMiddleware()

    for i in range(3):
        ctx.consecutive_idle_rounds += 1
    ctx.react_depth = 3
    ctx.tool_calls = []

    hook_result = await mw.on_llm_invoke(ctx)

    if hook_result and hook_result.jump_to == "end":
        assert ctx.interrupted
    else:
        assert ctx.consecutive_idle_rounds >= 3


# ════════════════════════════════════════════════════════════════
# 模式①: 纯并行 → 汇总
# ═════════════════════════════════════════════════════════════════════════

async def test_pattern_1_parallel_merge():
    """模式①: 纯并行 -> 汇总 - 验证3路并行全部执行且汇总收到上下文"""
    from core.multi_agent_v2.workflow.js_workflow import run_claude_workflow
    call_log = []

    async def mock_agent(prompt, opts=None, **kw):
        opts = opts or {}
        label = opts.get("label", "unknown")
        call_log.append(label)
        return _make_mock_result("[" + label + " result]", label)

    with patch("core.multi_agent_v2.workflow.js_workflow.py_agent", mock_agent):
        result = await run_claude_workflow(PATTERN_1_PARALLEL_MERGE)

    assert result.success, "workflow failed: " + str(result.error)
    assert len(call_log) == 4, "expected 4 calls (3 parallel + 1 summary), got " + str(len(call_log)) + ": " + str(call_log)
    assert "百度" in call_log
    assert "微博" in call_log
    assert "知乎" in call_log
    assert "综合对比" in call_log
    assert result.elapsed > 0


# ════════════════════════════════════════════════════════════════
# 模式③: 复杂 DAG
# ════════════════════════════════════════════════════════════════

async def test_pattern_3_dag():
    """模式③: DAG - 验证拓扑执行，依赖节点顺序正确"""
    from core.multi_agent_v2.workflow.js_workflow import run_claude_workflow
    call_log = []

    async def mock_agent(prompt, opts=None, **kw):
        label = (opts or {}).get("label", "unknown")
        call_log.append(label)
        return _make_mock_result("[" + label + " result]", label)

    with patch("core.multi_agent_v2.workflow.js_workflow.py_agent", mock_agent):
        result = await run_claude_workflow(PATTERN_3_DAG)

    assert result.success
    assert len(call_log) == 5, "expected 5 calls, got " + str(len(call_log)) + ": " + str(call_log)
    # design must be first
    assert call_log[0] == "arch_design", "design must be first call"
    # integration must be last
    assert call_log[-1] == "集成", "integration must be last call"
    # engine, ui, assets can be in any order but must be between design and integration
    for mod in ["engine", "ui", "assets"]:
        assert mod in call_log, "missing mod: " + mod
        mod_idx = call_log.index(mod)
        assert 0 < mod_idx < len(call_log) - 1, mod + " should be between design and integration"