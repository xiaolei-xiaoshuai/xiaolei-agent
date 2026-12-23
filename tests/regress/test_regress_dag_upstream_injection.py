"""回归: $dag 上游依赖产物注入下游 agent prompt

## 现场（run 1794532546 超级玛丽两关开发）

集成测试节点任务："直接用 write_file 创建 ~/Desktop/mario_game/index.html，
按顺序加载 src 目录下的所有 JS 文件"，同时被告知"不要先读文件"。
$dag 上游 5 个 JS 模块节点的答复只停在 JS 侧 `ctx`，**未注入 Python agent
prompt**。agent 因而宣称"5 个 JS 模块文件均未创建"，被 AI 质检判
FAIL（exit_reason=completion_contract_unmet），级联导致 `集成` 也失败。

## 修法（3 处，全部在 core/multi_agent_v2/workflow/js_workflow.py）

1. JS `$dag`：在 `node.task(ctx)` 起跑前把 `ctx` 存入
   `globalThis._dagUpstreamCtx`，`finally` 里 `delete`（防跨节点/跨 batch 泄漏）。
2. JS `agent()`：读取 `globalThis._dagUpstreamCtx`，并入
   `_workflowContext.dagUpstream`，随 IPC 消息一同发给 Python。
3. Python `_handle_ipc`：从 `opts._workflowContext.dagUpstream` 取出上游产物，
   用 `_dag_upstream_prompt_block()` 构建前置文本，预置到 prompt 头部：
   【$dag 上游依赖产物（上游节点已交付，可直接引用）】

守卫点：Python 纯函数真值表 + JS 桥静态接线 + Node 端到端（$dag → agent() →
IPC 携带 dagUpstream）。
"""

import json
import shutil
import subprocess

import pytest

from core.multi_agent_v2.workflow import js_workflow as _jw
from core.multi_agent_v2.workflow.js_workflow import (
    ClaudeCodeWorkflow,
    _dag_upstream_prompt_block,
)

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")


# ── Python 纯函数：_dag_upstream_prompt_block ──────────────────────────

def test_dag_upstream_prompt_block_none():
    """None / 空 dict / 非 dict → None，不改 prompt。"""
    assert _dag_upstream_prompt_block(None) is None
    assert _dag_upstream_prompt_block({}) is None
    assert _dag_upstream_prompt_block("not a dict") is None
    assert _dag_upstream_prompt_block([1, 2]) is None


def test_dag_upstream_prompt_block_all_empty():
    """所有值都空 → None（不发空块）。"""
    assert _dag_upstream_prompt_block({"a": "", "b": "   ", "c": None}) is None


def test_dag_upstream_prompt_block_basic():
    """正常输入 → 带抬头 + 每条上游的条目。"""
    block = _dag_upstream_prompt_block({
        "游戏引擎": "已写入 src/engine.js，38.9 KB",
        "游戏对象": "已写入 src/objects.js，40.4 KB",
    })
    assert block is not None
    assert block.startswith("【$dag 上游依赖产物（上游节点已交付，可直接引用）】")
    assert "• 游戏引擎: 已写入 src/engine.js，38.9 KB" in block
    assert "• 游戏对象: 已写入 src/objects.js，40.4 KB" in block


def test_dag_upstream_prompt_block_truncate():
    """单条上游摘要截断至 600 字（P0-1，2026-11-21）。"""
    long_text = "x" * 800
    block = _dag_upstream_prompt_block({"dep": long_text})
    assert block is not None
    assert "• dep: " + "x" * 600 in block
    assert "x" * 601 not in block


def test_dag_upstream_prompt_block_multiple():
    """多个上游全部列出，不丢条目。"""
    block = _dag_upstream_prompt_block({
        "a": "alpha",
        "b": "beta",
        "c": "gamma",
    })
    assert "• a: alpha" in block
    assert "• b: beta" in block
    assert "• c: gamma" in block


# ── JS 桥静态接线 ──────────────────────────────────────────────────────

def _bridge() -> str:
    return ClaudeCodeWorkflow()._generate_node_bridge("/tmp/probe", args_json="undefined")


def test_bridge_dag_stores_ctx_before_task():
    """$dag 在 node.task 前把 ctx 存入 _dagUpstreamCtx（或 structuredCtx），finally 里清理。"""
    src = _bridge()
    # P0-1 (2026-11-21): 现在是 structuredCtx，但语义相同
    assert "_dagUpstreamCtx" in src, (
        "$dag 必须在 node.task 起跑前设 _dagUpstreamCtx"
    )
    assert "delete globalThis._dagUpstreamCtx;" in src, (
        "finally 里必须 delete _dagUpstreamCtx，防跨节点/跨 batch 泄漏"
    )


def test_agent_reads_dag_upstream_ctx():
    """agent() 把 _dagUpstreamCtx 并入 _workflowContext.dagUpstream。"""
    src = _bridge()
    assert "wfCtx.dagUpstream = dagUp" in src, (
        "agent() 必须把 _dagUpstreamCtx 并入 _workflowContext.dagUpstream"
    )
    assert "const dagUp = globalThis._dagUpstreamCtx;" in src


def test_handle_ipc_uses_dag_upstream_prompt_block():
    """Python _handle_ipc 调用 _dag_upstream_prompt_block 处理 dagUpstream。"""
    src = _jw.__file__
    with open(src, encoding="utf-8") as f:
        content = f.read()
    assert "_dag_upstream_prompt_block(wf_ctx.get(\"dagUpstream\"))" in content


# ── Node 端到端 ────────────────────────────────────────────────────────

@needs_node
def test_dag_sets_ctx_and_agent_carries_dagupstream():
    """$dag 在 node.task 前设 _dagUpstreamCtx；agent() 读取并写入
    opts._workflowContext.dagUpstream，随 IPC 发给 Python。

    用真 node 跑：内联定义 $dag + agent()（与桥内逻辑一致），mock send
    捕获 agent IPC 消息，检查目标节点的 _workflowContext.dagUpstream 是否
    包含上游节点产物。
    """
    from core.multi_agent_v2.workflow.js_workflow import _upstream_sanitize_js

    sanitize = _upstream_sanitize_js()

    code = (
        sanitize
        + "\n"
        + r"""
        // mock send：捕获 agent IPC 消息
        const captured = [];
        globalThis.send = async function(type, data) {
            captured.push({type, data});
            return {success: true, output: "mocked agent output"};
        };

        // 基础全局（与桥一致）
        globalThis._globalTask = '测试任务';
        globalThis._prevResults = {};
        globalThis._agentCount = 0;
        globalThis._agentCalls = [];
        globalThis._nodeOutputs = [];
        globalThis._dagEdges = [];
        globalThis._dagFailures = [];
        globalThis._retryEvents = [];
        globalThis._compressionWarnings = [];
        globalThis.currentPhase = null;

        // ── $dag（与桥内定义一致）──
        globalThis.$dag = async function(nodes) {
            const names = Object.keys(nodes);
            const graph = {};
            for (const name of names) {
                const spec = nodes[name];
                if (typeof spec === 'function') {
                    graph[name] = { deps: [], task: spec, status: 'pending', label: spec.label || name };
                } else {
                    const dependsRaw = spec.depends ?? spec.deps;
                    const deps = Array.isArray(dependsRaw) ? dependsRaw :
                                 (dependsRaw ? [dependsRaw] : []);
                    graph[name] = { deps, task: spec.task, status: 'pending', label: spec.label || name };
                }
            }
            const inDegree = {}, adj = {};
            for (const n of names) { inDegree[n] = 0; adj[n] = []; }
            for (const [name, node] of Object.entries(graph)) {
                for (const dep of node.deps) {
                    adj[dep] = adj[dep] || []; adj[dep].push(name); inDegree[name]++;
                }
            }
            const results = {};
            const settled = s => s === 'done' || s === 'failed' || s === 'skipped';
            let ready = names.filter(n => inDegree[n] === 0);
            while (ready.length > 0) {
                await Promise.allSettled(ready.map(async (name) => {
                    const node = graph[name];
                    if (node.deps.some(d => graph[d].status === 'failed' || graph[d].status === 'skipped')) {
                        node.status = 'skipped';
                        results[name] = null;
                        return;
                    }
                    const ctx = {};
                    for (const dep of node.deps) {
                        ctx[dep] = globalThis._upstreamSummary(results[dep]);
                        const nodeLabel = graph[dep].label;
                        if (nodeLabel && nodeLabel !== dep) ctx[nodeLabel] = ctx[dep];
                    }
                    // $dag 上游依赖产物：在 node.task 起跑前注入 _dagUpstreamCtx
                    globalThis._dagUpstreamCtx = ctx;
                    try {
                        results[name] = await node.task(ctx);
                        graph[name].status = 'done';
                    } catch (e) {
                        graph[name].status = 'failed'; results[name] = null;
                    } finally {
                        delete globalThis._dagUpstreamCtx;
                    }
                }));
                ready = names.filter(n => graph[n].status === 'pending' &&
                    graph[n].deps.every(d => settled(graph[d].status)));
            }
            return results;
        };

        // ── agent()（与桥内定义一致）──
        globalThis.agent = async function(prompt, opts = {}) {
            const label = opts.label || `Agent #${++globalThis._agentCount}`;
            const startTime = Date.now();
            const callIdx = globalThis._agentCalls.length;
            globalThis._agentCalls.push({label, prompt: ''+(prompt||'').substring(0,80), status: 'running', startTime, phase: currentPhase});

            const wfCtx = {
                globalTask: globalThis._globalTask || '',
                currentPhase: currentPhase || '',
                previousPhaseResults: globalThis._prevResults || {},
                agentIndex: globalThis._agentCount,
            };
            const dagUp = globalThis._dagUpstreamCtx;
            if (dagUp && typeof dagUp === 'object' && Object.keys(dagUp).length) {
                wfCtx.dagUpstream = dagUp;
            }
            const enhancedOpts = {...opts, _workflowContext: wfCtx};

            let result;
            try {
                result = await globalThis.send('agent', { prompt, opts: enhancedOpts });
            } catch (e) {
                throw e;
            }
            const call = globalThis._agentCalls[callIdx];
            call.status = 'done';
            call.endTime = Date.now();
            return result.output;
        };

        (async () => {
            const nodes = {
                'dep_node': {
                    task: async () => { return await agent('dep prompt', {label: '依赖节点'}); },
                    label: '依赖节点',
                },
                'target_node': {
                    task: async (ctx) => { return await agent('target prompt', {label: '目标节点'}); },
                    depends: ['dep_node'],
                    label: '目标节点',
                },
            };
            await $dag(nodes);

            const agentCalls = captured.filter(c => c.type === 'agent');
            const targetCall = agentCalls.find(
                c => c.data.opts && c.data.opts.label === '目标节点');
            const depCall = agentCalls.find(
                c => c.data.opts && c.data.opts.label === '依赖节点');

            const result = {
                target_has_dagUpstream: false,
                target_dagUpstream_keys: [],
                dep_has_dagUpstream: false,
                agent_call_count: agentCalls.length,
            };
            if (targetCall) {
                const wfCtx = targetCall.data.opts._workflowContext || {};
                result.target_has_dagUpstream = !!wfCtx.dagUpstream;
                result.target_dagUpstream_keys = wfCtx.dagUpstream
                    ? Object.keys(wfCtx.dagUpstream)
                    : [];
            }
            if (depCall) {
                const wfCtx = depCall.data.opts._workflowContext || {};
                result.dep_has_dagUpstream = !!wfCtx.dagUpstream;
            }
            process.stdout.write('RESULT:' + JSON.stringify(result));
        })();
        """
    )
    out = subprocess.run(
        [shutil.which("node"), "-e", code],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, (
        f"node 执行失败:\nSTDERR:\n{out.stderr}\nSTDOUT:\n{out.stdout}"
    )
    result_line = [l for l in out.stdout.splitlines() if l.startswith("RESULT:")]
    assert result_line, f"未看到 RESULT: 输出，完整 stdout:\n{out.stdout}"
    result = json.loads(result_line[0][len("RESULT:"):])
    assert result["agent_call_count"] >= 2, f"应有至少 2 个 agent 调用: {result}"
    assert result["target_has_dagUpstream"] is True, (
        "目标节点 agent 调用应携带 dagUpstream: {result}"
    )
    assert "dep_node" in result["target_dagUpstream_keys"], (
        "目标节点 dagUpstream 应含 dep_node: {result}"
    )
    # 依赖节点本身无上游 → dagUpstream 为空/不存在
    assert result["dep_has_dagUpstream"] is False, (
        "无上游的节点不应携带 dagUpstream: {result}"
    )
