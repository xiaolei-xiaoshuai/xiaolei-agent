"""
CLI 真实场景端到端测试: /orchestrate JS 编排链路

模拟 LLM 生成的 DAG workflow 中含 unknown dep 的场景，
走完整链路: ChatHandler._run_ad_hoc → run_claude_workflow → JS bridge → $dag

测试 3 个场景:
  1. 合法 DAG workflow → 成功，结果正确
  2. LLM 写错 dep 名的 DAG → $dag 抛明确 unknown dependency 错误（非 TypeError）
  3. 失败 agent 导致下游 skip → skip 传播正确

mock 层: py_agent（Python 侧 agent 执行）→ 返回 mock AgentResult，不烧真实 LLM。
"""
import asyncio
import sys
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.multi_agent_v2.orchestration.orchestrator import AgentResult


def _mock_agent_result(output: str = "mock-output", success: bool = True) -> AgentResult:
    """构造 mock AgentResult，跳过真实 LLM"""
    return AgentResult(
        success=success,
        output=output,
        error=None if success else "mock error",
        label="mock",
    )


async def _run_ad_hoc_with_script(script: str) -> SimpleNamespace:
    """
    直接走 ChatHandler._run_ad_hoc 的核心路径 (skip LLM 写 workflow 步骤)，
    mock py_agent 层，验证 run_claude_workflow → JS bridge → $dag 完整链路。

    Returns:
        SimpleNamespace(success, output, error, agent_graph)
    """
    # mock 掉 py_agent (js_workflow.py 里的 agent 调用)
    async def fake_py_agent(prompt, opts, subagent_type=None):
        return _mock_agent_result()

    with patch("core.multi_agent_v2.workflow.js_workflow.py_agent", fake_py_agent):
        from core.multi_agent_v2.workflow import run_claude_workflow
        wr = await run_claude_workflow(script)

    return SimpleNamespace(
        success=wr.success,
        output=wr.output,
        error=wr.error,
        agent_graph=wr.agent_graph,
    )


class TestOrchestrateDagChain:
    """$dag 多 agent 协作链路 (mock agent 层, 真实 JS bridge)"""

    @pytest.mark.asyncio
    async def test_valid_dag_workflow_succeeds(self):
        """合法 DAG (diamond) → 4 个 agent 全执行，结果正确"""
        script = """
        export const meta = {
            name: "test-dag-chain",
            description: "valid DAG chain test",
            phases: [{title: "设计"}, {title: "开发"}, {title: "测试"}],
        };
        export default async function() {
            const results = await $dag({
                design: async () => {
                    return await agent("设计系统架构", { label: "design" });
                },
                dev_a: {
                    depends: ["design"],
                    task: async (ctx) => await agent("开发模块A", { label: "dev_a", phase: "开发" }),
                },
                dev_b: {
                    depends: ["design"],
                    task: async (ctx) => await agent("开发模块B", { label: "dev_b", phase: "开发" }),
                },
                test: {
                    depends: ["dev_a", "dev_b"],
                    task: async (ctx) => await agent("集成测试", { label: "test", phase: "测试" }),
                },
            });
            return results;
        }
        """
        result = await _run_ad_hoc_with_script(script)
        assert result.success, f"workflow 应成功: {result.error}"
        output = result.output
        assert isinstance(output, dict), f"output 应为 dict: {type(output)}"
        assert "design" in output, f"results 应含 design 节点: {list(output.keys())}"
        assert "dev_a" in output, f"results 应含 dev_a 节点: {list(output.keys())}"
        assert "dev_b" in output, f"results 应含 dev_b 节点: {list(output.keys())}"
        assert "test" in output, f"results 应含 test 节点: {list(output.keys())}"
        print(f"  ✅ 合法 DAG 4 节点全通过: {list(output.keys())}")

    @pytest.mark.asyncio
    async def test_unknown_dep_throws_clear_error(self):
        """LLM 写错 dep 名 → 明确 unknown dependency 错误，不崩溃"""
        script = """
        export const meta = {
            name: "test-unknown-dep",
            description: "LLM hallucinated dep name",
            phases: [],
        };
        export default async function() {
            try {
                const results = await $dag({
                    arch: async () => await agent("设计", { label: "arch" }),
                    dev: { depends: ["arch"], task: async () => await agent("开发", { label: "dev" }) },
                    // LLM 幻觉: 写成了 "test_agent" 而非 "test"
                    test_agent: { depends: ["nonexistent_dep_xyz"], task: async () => "should-not-run" },
                });
                return { ok: true, results };
            } catch (e) {
                return { ok: false, error: String(e) };
            }
        }
        """
        result = await _run_ad_hoc_with_script(script)
        assert result.success, f"workflow 层面 JS catch 了，应 success: {result.error}"
        out = result.output
        assert out["ok"] is False, f"unknown dep 应捕获错误: {out}"
        assert "unknown dependency" in out["error"], (
            f"错误信息应含 'unknown dependency': {out['error']}"
        )
        assert "nonexistent_dep_xyz" in out["error"], (
            f"错误信息应含具体 dep 名: {out['error']}"
        )
        print(f"  ✅ unknown dep 明确错误: {out['error'][:80]}")

    @pytest.mark.asyncio
    async def test_unknown_dep_no_typeerror_leak(self):
        """unknown dep 的错误字符串不应是裸 TypeError"""
        script = """
        export const meta = { name: "test-no-typeerror", description: "", phases: [] };
        export default async function() {
            try {
                await $dag({
                    a: async () => "A",
                    b: { depends: ["ghost"], task: async () => "B" },
                });
                return { ok: true };
            } catch (e) {
                return { ok: false, error: String(e) };
            }
        }
        """
        result = await _run_ad_hoc_with_script(script)
        out = result.output
        assert out["ok"] is False
        err = out["error"]
        assert "Cannot read properties of undefined" not in err, (
            f"裸 TypeError 泄漏（修复未生效）: {err}"
        )
        print(f"  ✅ 无 TypeError 泄漏")

    @pytest.mark.asyncio
    async def test_partial_failure_skip_propagation(self):
        """某节点 agent 失败 → 直接依赖它的下游被 skip，独立下游正常执行

        2026-11-05（批 4 修⑭）语义迁移：旧断言 `result.success` 为真是「$dag 内部
        catch 之后顶层照样报成功」的假成功口径（当时 `_agentCalls` 里没有直接抛错的
        节点，失败在协作图上根本看不见）。现在失败节点与 skipped 节点都会登记进
        协作图，顶层如实报 success=False、partial 带 failed/skipped 明细。
        结果传播语义（null / 正常值）不变。
        """
        script = """
        export const meta = { name: "test-skip-prop", description: "", phases: [] };
        export default async function() {
            const results = await $dag({
                ok_node: async () => "ok-result",
                bad_node: async () => {
                    // 模拟 agent 返回 success=False → $dag 内部 catch → status='failed'
                    throw new Error("agent failed: mock");
                },
                skip_me: {
                    depends: ["bad_node"],
                    task: async () => "should-be-skipped",
                },
                run_me: {
                    depends: ["ok_node"],
                    task: async () => "should-run",
                },
            });
            return results;
        }
        """
        result = await _run_ad_hoc_with_script(script)
        assert not result.success, "有节点失败/被跳过 → 顶层不能报成功"
        assert "bad_node" in str(result.error or "")
        out = result.output
        assert out["ok_node"] == "ok-result", f"ok_node={out['ok_node']}"
        assert out["bad_node"] is None, f"bad_node 失败应为 null: {out['bad_node']}"
        assert out["skip_me"] is None, f"skip_me 依赖失败节点应被 skip: {out['skip_me']}"
        assert out["run_me"] == "should-run", f"run_me 依赖成功节点应正常: {out['run_me']}"
        print(f"  ✅ skip 传播正确: skip_me=null, run_me=should-run")

    @pytest.mark.asyncio
    async def test_mixed_dag_with_unknown_dep_fails_whole(self):
        """合法节点与 unknown dep 混合 → 整个 $dag 抛错（inDegree 构建阶段拦截）"""
        script = """
        export const meta = { name: "test-mixed-fail", description: "", phases: [] };
        export default async function() {
            try {
                await $dag({
                    good: async () => "good",
                    bad: { depends: ["phantom_node"], task: async () => "bad" },
                });
                return { ok: true };
            } catch (e) {
                return { ok: false, error: String(e) };
            }
        }
        """
        result = await _run_ad_hoc_with_script(script)
        out = result.output
        assert out["ok"] is False, f"含 unknown dep 应整体失败: {out}"
        assert "unknown dependency" in out["error"]
        assert "phantom_node" in out["error"]
        print(f"  ✅ 混合图整体失败: {out['error'][:60]}")


class TestOrchestrateParallelChain:
    """parallel() 多 agent 并行协作链路"""

    @pytest.mark.asyncio
    async def test_parallel_agents_all_settled(self):
        """parallel() 3 个 agent thunk，全成功，结果数组正确"""
        script = """
        export const meta = { name: "test-parallel", description: "", phases: [] };
        export default async function() {
            const results = await parallel([
                () => agent("任务A", { label: "A" }),
                () => agent("任务B", { label: "B" }),
                () => agent("任务C", { label: "C" }),
            ]);
            return { results };
        }
        """
        result = await _run_ad_hoc_with_script(script)
        assert result.success, f"parallel workflow 应成功: {result.error}"
        out = result.output
        assert isinstance(out["results"], list), f"results 应为列表: {out}"
        assert len(out["results"]) == 3, f"应含 3 个结果: {out['results']}"
        # mock agent 返回 "mock-output"
        for i, r in enumerate(out["results"]):
            assert r == "mock-output", f"第 {i} 个结果应为 mock-output: {r}"
        print(f"  ✅ parallel 3 agents 全通过")

    @pytest.mark.asyncio
    async def test_parallel_one_fails_others_settle(self):
        """parallel() 中 1 个 thunk 失败（throw），其他正常，失败位为 null"""
        script = """
        export const meta = { name: "test-parallel-fail", description: "", phases: [] };
        export default async function() {
            const results = await parallel([
                () => "结果X",
                () => { throw new Error("故意失败"); },
                () => "结果Z",
            ]);
            return { results };
        }
        """
        result = await _run_ad_hoc_with_script(script)
        assert result.success
        out = result.output
        assert out["results"][0] == "结果X"
        assert out["results"][1] is None, f"失败 thunk 应为 null: {out['results'][1]}"
        assert out["results"][2] == "结果Z"
        print(f"  ✅ parallel 容错: [X, null, Z]")


class TestOrchestratePipelineChain:
    """pipeline() 无屏障流水线链路"""

    @pytest.mark.asyncio
    async def test_pipeline_stages_execute(self):
        """pipeline 3 items × 2 stages，结果数组正确"""
        script = """
        export const meta = { name: "test-pipeline", description: "", phases: [] };
        export default async function() {
            const results = await pipeline(
                ["apple", "banana", "cherry"],
                (item) => item.toUpperCase(),
                (prev, item, idx) => `${idx}:${prev}`,
            );
            return { results };
        }
        """
        result = await _run_ad_hoc_with_script(script)
        assert result.success, f"pipeline workflow 应成功: {result.error}"
        out = result.output
        assert out["results"] == ["0:APPLE", "1:BANANA", "2:CHERRY"], (
            f"pipeline 结果不符: {out['results']}"
        )
        print(f"  ✅ pipeline 2 stages × 3 items: {out['results']}")
