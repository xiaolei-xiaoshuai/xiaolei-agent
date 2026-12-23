"""
$dag() 端到端链路测试

$dag 完全在 JS bridge 内部执行，task 用纯 JS 函数（无 IPC 到 Python agent），
所以这些测试直接走完整 Node.js bridge → result.json → WorkflowResult 链路。

覆盖：
  1. 正常 diamond DAG（A→B,C→D）
  2. 依赖传递（downstream 拿到 upstream 结果）
  3. 某节点失败 → 直接依赖它的节点被 skipped
  4. 独立节点（无依赖）正常执行
  5. unknown dep 名 → 抛明确 "$dag: unknown dependency" 错误（非 TypeError）
  6. 函数形式 spec（spec 是 function 而非 object）
  7. 未知 dep + 合法 dep 混合 → 校验发生在 inDegree 构建阶段（整体崩）
"""
import json
import sys
import os
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow, WorkflowConfig


def _run(workflow_script: str, timeout: int = 30) -> dict:
    """跑完整 bridge 链路，返回 result JSON（而非 WorkflowResult，便于断言 error 字符串）"""
    runtime = ClaudeCodeWorkflow(WorkflowConfig(timeout=timeout))
    # 直接调 run，拿 WorkflowResult
    import asyncio
    result = asyncio.get_event_loop().run_until_complete(runtime.run(workflow_script)) if False else None
    # 用 asyncio.run 在新 loop 里跑
    result = asyncio.run(runtime.run(workflow_script))
    assert result is not None
    return result


class TestDagHappyPath:
    """$dag 正常路径"""

    @pytest.mark.asyncio
    async def test_diamond_dag(self):
        """A→B,C→D 的 diamond 拓扑，结果字典含全部 4 个节点"""
        script = """
        export const meta = { name: "test-dag-diamond", description: "", phases: [] };
        export default async function() {
            const results = await $dag({
                a: async () => "A-result",
                b: { depends: ["a"], task: async (ctx) => "B:" + ctx.a },
                c: { depends: ["a"], task: async (ctx) => "C:" + ctx.a },
                d: { depends: ["b", "c"], task: async (ctx) => "D:" + ctx.b + ":" + ctx.c },
            });
            return { results };
        }
        """
        result = await ClaudeCodeWorkflow(WorkflowConfig(timeout=30)).run(script)
        assert result.success, f"DAG 执行失败: {result.error}"
        r = result.output["results"]
        assert r["a"] == "A-result", f"a={r['a']}"
        assert r["b"] == "B:A-result", f"b={r['b']}"
        assert r["c"] == "C:A-result", f"c={r['c']}"
        assert r["d"] == "D:B:A-result:C:A-result", f"d={r['d']}"
        print(f"  ✅ diamond DAG 结果: {r}")

    @pytest.mark.asyncio
    async def test_independent_nodes_parallel(self):
        """无依赖节点应全部出现在结果中"""
        script = """
        export const meta = { name: "test-dag-indep", description: "", phases: [] };
        export default async function() {
            const results = await $dag({
                x: async () => "X",
                y: async () => "Y",
                z: async () => "Z",
            });
            return { results };
        }
        """
        result = await ClaudeCodeWorkflow(WorkflowConfig(timeout=30)).run(script)
        assert result.success
        r = result.output["results"]
        assert r == {"x": "X", "y": "Y", "z": "Z"}, f"独立节点结果={r}"
        print(f"  ✅ 独立节点 DAG: {r}")

    @pytest.mark.asyncio
    async def test_function_spec(self):
        """spec 是 function 形式（非 object with task）应正常工作"""
        script = """
        export const meta = { name: "test-dag-func", description: "", phases: [] };
        export default async function() {
            const results = await $dag({
                a: async () => "A",
                b: { depends: ["a"], task: async (ctx) => ctx.a + "B" },
            });
            return { results };
        }
        """
        result = await ClaudeCodeWorkflow(WorkflowConfig(timeout=30)).run(script)
        assert result.success
        assert result.output["results"]["b"] == "AB"
        print(f"  ✅ 函数 spec DAG 通过")

    @pytest.mark.asyncio
    async def test_downstream_skipped_when_upstream_fails(self):
        """上游节点失败时，直接依赖它的下游节点应被标记为 skipped（null）

        2026-11-05（批 4 修⑭）语义迁移：旧断言 `result.success` 为真是「$dag 内部
        catch 之后顶层照样报成功」的假成功口径 —— 它成立只是因为普通任务节点不进
        `_agentCalls`，失败在协作图上根本看不见。现在失败/跳过/完成的节点都会登记，
        顶层如实报 success=False + partial 明细。结果传播语义（null / 正常值）不变。
        """
        script = """
        export const meta = { name: "test-dag-skip", description: "", phases: [] };
        export default async function() {
            const results = await $dag({
                ok:  async () => "ok-result",
                bad: async () => { throw new Error("故意失败"); },
                use_bad: { depends: ["bad"], task: async () => "should-not-run" },
                use_ok:  { depends: ["ok"],  task: async () => "should-run" },
            });
            return { results };
        }
        """
        result = await ClaudeCodeWorkflow(WorkflowConfig(timeout=30)).run(script)
        assert not result.success, "有节点失败/被跳过 → 顶层不能报成功"
        partial = (result.metadata or {}).get("partial") or {}
        assert partial.get("failed") == ["bad"], partial
        assert partial.get("skipped") == ["use_bad"], partial
        assert partial.get("total") == 4 and partial.get("completed") == 2, partial
        r = result.output["results"]
        assert r["ok"] == "ok-result", f"ok={r['ok']}"
        assert r["bad"] is None, f"bad 应被 catch 后设为 null: {r['bad']}"
        assert r["use_bad"] is None, f"use_bad 依赖 bad（failed）应被 skip 为 null: {r['use_bad']}"
        assert r["use_ok"] == "should-run", f"use_ok 依赖 ok（done）应正常执行: {r['use_ok']}"
        print(f"  ✅ 失败 skip 传播: bad=null, use_bad=null, use_ok=should-run")


class TestDagUnknownDep:
    """$dag unknown dependency 防御（2026-10-17 修复）"""

    @pytest.mark.asyncio
    async def test_unknown_dep_throws_clear_error_not_typeerror(self):
        """LLM 写错 dep 名（'gamdev' 而非 'game_dev'）时应抛明确 unknown dependency 错误"""
        script = """
        export const meta = { name: "test-dag-unknown-dep", description: "", phases: [] };
        export default async function() {
            try {
                const results = await $dag({
                    game_dev: async () => "dev",
                    test: { depends: ["gamdev"], task: async () => "test" },  // ← dep 名写错
                });
                return { ok: true, results };
            } catch (e) {
                return { ok: false, error: String(e) };
            }
        }
        """
        result = await ClaudeCodeWorkflow(WorkflowConfig(timeout=30)).run(script)
        assert result.success, f"workflow 层面应成功（JS 内部 catch）: {result.error}"
        out = result.output
        assert out["ok"] is False, f"应捕获错误: {out}"
        assert "unknown dependency" in out["error"], f"错误信息应含 'unknown dependency': {out['error']}"
        assert "gamdev" in out["error"], f"错误信息应含具体 dep 名 'gamdev': {out['error']}"
        assert "test" in out["error"], f"错误信息应含触发节点名 'test': {out['error']}"
        print(f"  ✅ unknown dep 明确错误: {out['error']}")

    @pytest.mark.asyncio
    async def test_unknown_dep_typeerror_not_leaked(self):
        """unknown dep 的错误字符串不应包含 TypeError / 'undefined' 字样"""
        script = """
        export const meta = { name: "test-dag-unknown-typeerror", description: "", phases: [] };
        export default async function() {
            try {
                await $dag({
                    a: async () => "A",
                    b: { depends: ["nonexistent_node_xyz"], task: async () => "B" },
                });
                return { ok: true };
            } catch (e) {
                return { ok: false, error: String(e) };
            }
        }
        """
        result = await ClaudeCodeWorkflow(WorkflowConfig(timeout=30)).run(script)
        out = result.output
        assert out["ok"] is False
        err = out["error"]
        # 不应是裸 TypeError
        assert "Cannot read properties of undefined" not in err, f"裸 TypeError 泄漏: {err}"
        assert "unknown dependency" in err, f"应含明确提示: {err}"
        print(f"  ✅ 无 TypeError 泄漏: {err}")

    @pytest.mark.asyncio
    async def test_valid_dag_not_false_positive(self):
        """合法 DAG（dep 全部存在）不应误报 unknown dependency"""
        script = """
        export const meta = { name: "test-dag-valid", description: "", phases: [] };
        export default async function() {
            const results = await $dag({
                arch: async () => "arch-ok",
                dev:  { depends: ["arch"], task: async (ctx) => "dev:" + ctx.arch },
            });
            return { results };
        }
        """
        result = await ClaudeCodeWorkflow(WorkflowConfig(timeout=30)).run(script)
        assert result.success, f"合法 DAG 不应报 unknown dependency: {result.error}"
        assert result.output["results"]["dev"] == "dev:arch-ok"
        print(f"  ✅ 合法 DAG 无误报")


class TestDagMixed:
    """混合场景：unknown dep 与合法节点同图"""

    @pytest.mark.asyncio
    async def test_unknown_dep_in_valid_graph_fails_whole_dag(self):
        """inDegree 构建阶段遇 unknown dep → 整个 $dag 抛错（而非部分执行）"""
        script = """
        export const meta = { name: "test-dag-mixed", description: "", phases: [] };
        export default async function() {
            try {
                const results = await $dag({
                    good:  async () => "good-result",
                    bad:   { depends: ["ghost_node"], task: async () => "bad" },
                });
                return { ok: true, results };
            } catch (e) {
                return { ok: false, error: String(e) };
            }
        }
        """
        result = await ClaudeCodeWorkflow(WorkflowConfig(timeout=30)).run(script)
        out = result.output
        assert out["ok"] is False, f"含 unknown dep 的 DAG 应整体失败: {out}"
        assert "unknown dependency" in out["error"]
        assert "ghost_node" in out["error"]
        print(f"  ✅ unknown dep 整体失败: {out['error']}")


if __name__ == "__main__":
    import sys
    pytest.main([__file__, "-v", "-s"])
