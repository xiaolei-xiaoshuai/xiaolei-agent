import { fileURLToPath } from 'url';
import { dirname, join } from 'path';
import { writeFile } from 'fs/promises';
import { readFileSync } from 'fs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

const TEMP_DIR = "{{TEMP_DIR}}";
const RESULT_FILE = join(TEMP_DIR, 'result.json');

// ============================================
// IPC 层 — __IPC__: 协议
// ============================================

let msgId = 0;
const pending = new Map();

function send(type, data) {
    const id = ++msgId;
    const p = new Promise((resolve, reject) => {
        pending.set(id, { resolve, reject });
    });
    const line = `__IPC__:${JSON.stringify({ id, type, data })}\n`;
    process.stdout.write(line);
    return p;
}

function handleResponse(msg) {
    const id = msg.id;
    const h = pending.get(id);
    if (!h) return;
    pending.delete(id);
    if (msg.error) {
        h.reject(new Error(msg.error));
    } else {
        h.resolve(msg.result);
    }
}

let _inputBuffer = '';
process.stdin.on('data', data => {
    _inputBuffer += data.toString();
    const lines = _inputBuffer.split('\n');
    _inputBuffer = lines.pop() || '';
    for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        try {
            if (trimmed.startsWith('__IPC__:')) {
                const msg = JSON.parse(trimmed.substring(8));
                handleResponse(msg);
            }
        } catch (e) {
            console.error('[Bridge] IPC parse error:', e);
        }
    }
});

// ============================================
// Claude Code 兼容的原语
// ============================================

let currentPhase = null;
const phaseRecords = [];
const logs = [];

// 工作流上下文寄存器（由 JS 脚本设置）
globalThis._globalTask = '';
globalThis._prevResults = {};
globalThis._agentCount = 0;
globalThis._agentCalls = [];  // 跟踪每个 agent 调用用于协作图
globalThis._dagEdges = [];    // 跟踪 DAG 边用于协作图
globalThis._retryEvents = []; // ponytail: 重试/重规划事件
globalThis._compressionWarnings = []; // ponytail: 上下文压缩事件

// ── 上游摘要净化（2026-11-05，批 4 修⑪；运行期真源 = js_upstream.js）──
// 参考副本与运行期同语义：剥掉整行收尾语（任务已完成/如需继续/…）+ 加抬头；
// 一行都没剥就原样返回（JSON 输出必须能继续被 JSON.parse）。
globalThis._upstreamSummary = function (v) {
  if (typeof v !== 'string' || !v.trim()) return v;
  var META = [
    /^(任务已完成|任务完成|已完成)[。！!，,]/,
    /^(任务已完成|任务完成|已完成)$/,
    /^以上[,，]?\s*(任务)?已完成$/,
    /^如需继续/,
    /^如需进一步/,
    /^下一步建议/,
    /^随时可以接手/,
    /^后续可(以)?接着/
  ];
  var lines = v.split('\n');
  var kept = [];
  var stripped = 0;
  for (var i = 0; i < lines.length; i++) {
    var t = lines[i].trim().replace(/^[>*\-]+\s*/, '').replace(/^[✅✔✓]\s*/, '');
    var isMeta = false;
    if (t) {
      for (var j = 0; j < META.length; j++) {
        if (META[j].test(t)) { isMeta = true; break; }
      }
    }
    if (isMeta) { stripped++; continue; }
    kept.push(lines[i]);
  }
  if (stripped === 0) return v;
  var body = kept.join('\n').trim();
  if (!body) return v;
  return '【上游节点产物 · 不是本任务的结果，本任务仍需自己完成】\n' + body;
};

// ── Budget 追踪（支持多模型） ──
let _budgetSpent = 0;
const _budgetModelSpent = {};

const budget = {
    total: {{BUDGET_TOTAL}},
    spent() {
        return _budgetSpent;
    },
    remaining() {
        return Math.max(0, this.total - _budgetSpent);
    },
    modelSpent: _budgetModelSpent,
    /** 汇报 token 消耗给 Python 端（全局 budget 同步） */
    async report(amount, model = 'default') {
        _budgetSpent += amount;
        _budgetModelSpent[model] = (_budgetModelSpent[model] || 0) + amount;
        await send('budget_report', { amount, model }).catch(() => {});
    },
};
globalThis.budget = budget;

// ── args: 外部传入的参数 ──
globalThis.args = {{ARGS_JSON}};

// ── phase() ──
globalThis.phase = async function(title) {
    currentPhase = title;
    phaseRecords.push({ title, start: Date.now() });
    console.log(`[Phase] === ${title} ===`);
    await send('phase', title);
};

// ── log() ──
globalThis.log = async function(msg) {
    logs.push({ ts: Date.now(), msg });
    console.log(`[Log] ${msg}`);
    await send('log', msg);
};

// ── agent() — 调用子 Agent（支持多模型路由、Resume 缓存） ──
globalThis.agent = async function(prompt, opts = {}) {
    const label = opts.label || `Agent #${++globalThis._agentCount}`;
    const startTime = Date.now();
    const callIdx = globalThis._agentCalls.length;
    globalThis._agentCalls.push({label, prompt: ''+(prompt||'').substring(0,80), status: 'running', startTime, phase: currentPhase});
    console.log(`[Agent] ${label}${opts.model ? ' [' + opts.model + ']' : ''}: ${String(prompt).substr(0, 100)}`);

    // 自动注入工作流上下文
    const ctx = {
        globalTask: globalThis._globalTask || '',
        currentPhase: currentPhase || '',
        previousPhaseResults: globalThis._prevResults || {},
        agentIndex: globalThis._agentCount,
    };
    const enhancedOpts = {...opts, _workflowContext: ctx};

    let result;
    try {
        result = await send('agent', { prompt, opts: enhancedOpts });
    } catch (e) {
        const call = globalThis._agentCalls[callIdx];
        call.status = 'failed';
        call.endTime = Date.now();
        call.duration = call.endTime - startTime;
        call.error = e.message;
        globalThis._retryEvents.push({label, type: 'fail', time: Date.now()});
        throw e;
    }
    // ponytail: error grading — success=False always fails the workflow
    if (!result.success) {
        const call = globalThis._agentCalls[callIdx];
        const _base = result.error || result.diagnostic || result.exit_reason || 'agent failed';
        const _partial = (typeof result.output === 'string' ? result.output.trim() : '');
        call.status = 'failed';
        call.endTime = Date.now();
        call.duration = call.endTime - startTime;
        call.error = _partial ? `${_base}\n${_partial}` : _base;
        globalThis._retryEvents.push({label, type: 'fail', time: Date.now()});
        // 2026-10-27: 失败但 harness 给了机械交代 (读过/写过哪些文件) → 不中止
        // 整条编排。旧行为一律 throw, 单 agent 编排最终只剩
        // "编排完成但无结果: Error: agent failed" —— 用户连"它读过什么"都看不到
        // (真机 session ex_191cd1df / 69229af4 同款)。机械交代自带"不是模型结论"
        // 标注, call.status 仍记 failed, 面板照样能看到失败。
        if (_partial && result.metadata && result.metadata.mechanical_fallback) {
            console.log(`[Agent] ${label}: 失败, 已用机械交代兜底 (${_partial.length} 字符)`);
            globalThis._compressionWarnings.push({label, type: 'mechanical_fallback', detail: _base});
            return _partial;
        }
        throw new Error(_partial ? `${_base}\n\n${_partial}` : _base);
    }
    // non-fatal diagnostic on success: log but return output
    if (result.exit_reason && result.exit_reason !== 'plan_completed' && result.exit_reason !== 'completed_with_answer') {
        console.log(`[Agent] ${label}: succeeded with ${result.exit_reason}`);
    }

    const call = globalThis._agentCalls[callIdx];
    call.status = 'done';
    call.endTime = Date.now();
    call.duration = call.endTime - startTime;
    call.model = opts.model || 'default';
    call.executionTime = result.executionTime || 0;
    // ponytail: 记录 Agent 返回的元数据（含截断警告等）
    if (result.metadata) {
        call.metadata = result.metadata;
        if (result.metadata.truncated) {
            globalThis._compressionWarnings.push({label, type: 'truncation', detail: result.metadata.truncationDetail || '输出被截断'});
        }
    }

    // Schema 解析
    if (opts.schema && result.output) {
        try {
            if (typeof result.output === 'string') {
                result.output = JSON.parse(result.output);
            }
        } catch (e) {
            console.warn('[Agent] Schema parse failed:', e.message);
        }
    }

    // ponytail: output 为 null/undefined 时返回空字符串，防止下游 .slice() 崩溃
    const _out = result.output;
    if (opts.fullResult) {
        if (_out == null) result.output = "";
        return result;
    }
    if (_out == null) return "";
    return _out;
};

// ── batchAgents() — 批量并行执行 Agent（一次 IPC 搞定 parallel） ──
globalThis.batchAgents = async function(agentSpecs, timeout = 120) {
    console.log(`[BatchAgents] Starting ${agentSpecs.length} agents...`);
    const result = await send('batch_agents', { agents: agentSpecs, timeout });
    return result;
};

// ── parallel() — 并行执行（有屏障） ──
globalThis.parallel = async function(thunks) {
    console.log(`[Parallel] Starting ${thunks.length} tasks...`);
    const settled = await Promise.allSettled(
        thunks.map(t => {
            try {
                const r = typeof t === 'function' ? t() : t;
                return r instanceof Promise ? r : Promise.resolve(r);
            } catch (e) {
                return Promise.reject(e);
            }
        })
    );
    console.log(`[Parallel] ${settled.length} tasks completed`);
    return settled.map(r => {
        if (r.status === 'rejected') return null;
        return r.value ?? null;
    });
};

// ── $dag() — 声明式 DAG 图编排 ──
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
            for (const dep of deps) {
                globalThis._dagEdges.push({ from: dep, to: name });
            }
        }
    }
    // 节点值必须是可调用 task —— 把 run/deps 当成 task/depends 是 LLM 常见笔误，
    // 旧实现要等节点跑起来才 TypeError（还被 catch 成 failed → 下游静默 skip）。
    for (const name of names) {
        if (typeof graph[name].task !== 'function') {
            throw new Error(`$dag: node "${name}" 没有可调用的 task —— 对象形态必须写成 { task: () => ..., depends: [...] }（不是 run/deps）`);
        }
    }
    const inDegree = {}, adj = {};
    for (const n of names) { inDegree[n] = 0; adj[n] = []; }
    for (const [name, node] of Object.entries(graph)) {
        for (const dep of node.deps) {
            if (!graph[dep]) {
                throw new Error(`$dag: unknown dependency "${dep}" (node "${name}" — 该节点名未在本 DAG 中定义，请检查 LLM 生成的 DAG 依赖名是否正确`);
            }
            adj[dep] = adj[dep] || []; adj[dep].push(name); inDegree[name]++;
        }
    }
    const results = {};
    const settled = s => s === 'done' || s === 'failed' || s === 'skipped';
    // 2026-11-05 (批 4 修⑭): 协作图登记。真 agent() 节点在起跑时 agent() 自己会
    // push 一条记录, 所以这里只在「跑完之后仍查不到该 label」时补一条 —— 覆盖
    // 脚本里直接写 task 函数的普通节点(它们以前不会出现在 agent_graph 里)。
    const _nodeKnown = (name, label) => globalThis._agentCalls.some(
        n => n && (n.label === label || n.label === name));
    const _registerNode = (name, label, status, extra) => {
        try {
            if (_nodeKnown(name, label)) return;
            globalThis._agentCalls.push(Object.assign({
                label: label,
                prompt: '',
                status: status,
                startTime: Date.now(),
                endTime: Date.now(),
                duration: 0,
                phase: currentPhase,
            }, extra || {}));
        } catch (e) {}
    };
    let ready = names.filter(n => inDegree[n] === 0);
    while (ready.length > 0) {
        await Promise.allSettled(ready.map(async (name) => {
            const node = graph[name];
            // 上游 failed/skipped → 本节点跳过。跳过必须算"已定局"，否则下游会永远
            // 停在 pending、静默从 results 里消失（一个节点失败吞掉整棵下游子树）。
            if (node.deps.some(d => graph[d].status === 'failed' || graph[d].status === 'skipped')) {
                node.status = 'skipped';
                results[name] = null;
                // 2026-11-05 (批 4 修⑭): 跳过也要登记进协作图, 否则节点凭空消失 ——
                // 现场 run 1793803589 脚本 6 个节点, 快照 agent_graph 只有 5 个。
                try {
                    const _skippedDeps = node.deps.filter(
                        d => graph[d].status === 'failed' || graph[d].status === 'skipped');
                    _registerNode(name, node.label || name, 'skipped', {
                        skipReason: '上游未完成: ' + _skippedDeps.join(', '),
                    });
                } catch (e) {}
                return;
            }
            const ctx = {};
            for (const dep of node.deps) {
                // 上游摘要净化 (2026-11-05, 批 4 修⑪) — 与 js_upstream.js 同语义
                // 2026-11-23: 防御性处理 —— 上游返回 null/undefined/数组/非字符串时
                // 不让 _upstreamSummary 或下游按字符串使用抛 TypeError(not iterable)。
                let _up = null;
                try { _up = globalThis._upstreamSummary(results[dep]); } catch (e) { _up = null; }
                if (_up === null || _up === undefined) _up = '';
                if (Array.isArray(_up)) _up = _up.filter(x => x != null).map(x => String(x)).join('\n');
                if (typeof _up !== 'string') _up = String(_up || '');
                ctx[dep] = _up;
                // ctx 别名兜底 (2026-11-01): 下游写 ctx["<label>"] 也能拿到值
                const nodeLabel = graph[dep].label;
                if (nodeLabel && nodeLabel !== dep) ctx[nodeLabel] = ctx[dep];
            }
            try {
                results[name] = await node.task(ctx);
                graph[name].status = 'done';
                // 普通任务节点(非 agent())也登记成 done, 否则计数会写「0 完成」
                _registerNode(name, node.label || name, 'done');
            } catch (e) {
                graph[name].status = 'failed'; results[name] = null;
                globalThis._retryEvents.push({label: name, type: 'dag_fail', time: Date.now()});
                // 2026-11-05 (批 4 修⑭): 直接抛错的节点也要在协作图里看得见。
                _registerNode(name, node.label || name, 'failed', {
                    error: String(e).substring(0, 200),
                });
                console.warn('[DAG] "' + name + '" failed:', String(e).substring(0, 200));
            }
        }));
        ready = names.filter(n => graph[n].status === 'pending' &&
            graph[n].deps.every(d => settled(graph[d].status)));
    }
    // 拓扑收敛检查: 还剩 pending = 环（跳过已传播，别的原因到不了这里）。旧实现
    // 直接 return {}，用户只看到"编排完成但无结果"，不知道有几个节点根本没跑。
    const stuck = names.filter(n => graph[n].status === 'pending');
    if (stuck.length) {
        const detail = stuck.map(n => `${n} <- [${graph[n].deps.join(', ')}]`).join('; ');
        throw new Error(`$dag: 检测到循环依赖，${stuck.length} 个节点永远无法就绪: ${detail} —— 请检查 depends 是否绕回自身或上游`);
    }
    const failed = names.filter(n => graph[n].status === 'failed');
    const skipped = names.filter(n => graph[n].status === 'skipped');
    if (failed.length || skipped.length) {
        const done = names.length - failed.length - skipped.length;
        console.warn(`[DAG] 未全部完成: ${done}/${names.length} done; ` +
            `failed=[${failed.join(', ')}] skipped=[${skipped.join(', ')}]`);
    }
    return results;
};

// ── pipeline() — 无屏障流水线 ──
globalThis.pipeline = async function(items, ...stages) {
    console.log(`[Pipeline] Processing ${items.length} items through ${stages.length} stages...`);

    const results = await Promise.all(
        items.map(async (item, index) => {
            let current = item;
            try {
                for (const stage of stages) {
                    current = await (typeof stage === 'function' ? stage(current, item, index) : stage);
                }
                return current;
            } catch (e) {
                console.error(`[Pipeline] Item error (index=${index}):`, e);
                return null;
            }
        })
    );

    console.log(`[Pipeline] All items completed`);
    return results;
};

// ── workflow() — 嵌套子 Workflow ──
globalThis.workflow = async function(nameOrRef, args = {}) {
    const nameStr = typeof nameOrRef === 'string' ? nameOrRef : nameOrRef.scriptPath || '';
    console.log(`[Workflow] Starting sub-workflow: ${nameStr}`);
    const result = await send('workflow', { nameOrRef, args });
    // 只在真失败时抛；success=true 也可能带 advisory error（如"成功但无返回结果"），
    // 那是给上层展示的诊断，不该把父编排打断成失败。
    if (result.error && result.success !== true) throw new Error(result.error);
    if (result.output && typeof result.output === 'string') {
        try { return JSON.parse(result.output); } catch (e) { return result.output; }
    }
    return result.output;
};

// ============================================
// 主入口
// ============================================

async function main() {
    const scriptPath = process.argv[2];
    console.log('[Bridge] Loading workflow:', scriptPath);

    try {
        const module = await import('file://' + scriptPath.replace(/\\\\/g, '/'));
        const meta = module.meta || { name: 'unnamed', description: '' };

        console.log('[Bridge] Meta:', meta.name);

        let output;
        if (typeof module.default === 'function') {
            console.log('[Bridge] Running default export...');
            output = await module.default();
        } else if (typeof module.run === 'function') {
            console.log('[Bridge] Running module.run()...');
            output = await module.run();
        } else {
            throw new Error('No default export or run() function');
        }

        phaseRecords.forEach(pr => { if (!pr.end) pr.end = Date.now(); });

        // 成功路径也可能"没有任何返回结果": default() 返回 undefined（典型 `return ctx["集成"]`
        // 取到 undefined）, JSON.stringify 会把 output 字段整段丢掉 → Python 侧 output=None,
        // 上层只能报"编排完成但无结果", 用户完全看不到原因。
        const _isEmptyOutput = v => v === undefined || v === null
            || (typeof v === 'string' && v.trim() === '')
            || (Array.isArray(v) && v.length === 0)
            || (typeof v === 'object' && !Array.isArray(v) && Object.keys(v).length === 0);
        const _allNodes = globalThis._agentCalls;
        const _failedLabels = _allNodes.filter(n => n.status === 'failed').map(n => n.label);
        const _runningLabels = _allNodes.filter(n => n.status === 'running').map(n => n.label);
        // 2026-11-05 (批 4 修⑭): skipped 现在也进 _agentCalls（协作图可见），
        // 完成数要减掉它，否则「3 完成 / 2 失败」会算成「4 完成」骗人。
        const _skippedLabels = _allNodes.filter(n => n.status === 'skipped').map(n => n.label);
        const _doneCount = _allNodes.length - _failedLabels.length - _runningLabels.length - _skippedLabels.length;
        // 有节点失败/未收尾/被跳过 → 顶层不能报 success（2026-10-31 Super Mario run 1793454431:
        // 6 个节点 5 个失败, 脚本 return 了非空文本 → success=true, 用户看到"编排完成"）。
        // 部分交付仍保留在 output / partial 里, 但结论必须是失败, 否则上层无法区分。
        const _partialFailed = _failedLabels.length > 0 || _runningLabels.length > 0
            || _skippedLabels.length > 0;
        let emptyOutputError;
        let partialError;
        if (_isEmptyOutput(output)) {
            const parts = ['编排正常结束但没有任何返回结果（return 值为 undefined/null/空）'];
            if (_allNodes.length) parts.push(`agent ${_allNodes.length} 个: ${_doneCount} 完成 / ${_failedLabels.length} 失败 / ${_runningLabels.length} 未收尾` + (_skippedLabels.length ? ` / ${_skippedLabels.length} 未执行` : ''));
            if (_failedLabels.length) parts.push(`失败: ${_failedLabels.slice(0, 5).join(', ')}`);
            if (_runningLabels.length) parts.push(`未收尾: ${_runningLabels.slice(0, 5).join(', ')}`);
            if (_skippedLabels.length) parts.push(`未执行(上游失败): ${_skippedLabels.slice(0, 5).join(', ')}`);
            parts.push('常见原因: return 取了不存在的 ctx 键（如 ctx["<label>"] 而节点 key 是别的名字）, 或 $dag 上游失败导致下游被跳过');
            emptyOutputError = parts.join(' · ');
        }
        if (_partialFailed) {
            const parts = ['编排部分失败'];
            if (_allNodes.length) parts.push(`agent ${_allNodes.length} 个: ${_doneCount} 完成 / ${_failedLabels.length} 失败 / ${_runningLabels.length} 未收尾` + (_skippedLabels.length ? ` / ${_skippedLabels.length} 未执行` : ''));
            if (_failedLabels.length) parts.push(`失败: ${_failedLabels.slice(0, 5).join(', ')}`);
            if (_runningLabels.length) parts.push(`未收尾: ${_runningLabels.slice(0, 5).join(', ')}`);
            if (_skippedLabels.length) parts.push(`未执行(上游失败): ${_skippedLabels.slice(0, 5).join(', ')}`);
            parts.push('已完成节点的结果仍保留在 output 中');
            partialError = parts.join(' · ');
        }
        // advisory error：保留 success: true，只在 error 栏说清楚；实则失败则改为 false
        const resultSuccess = _partialFailed ? false : true;
        const resultError = [partialError, emptyOutputError].filter(Boolean).join(' · ') || undefined;
        if (resultError) console.warn('[Bridge] ' + resultError);

        const resultPayload = {
            success: resultSuccess,
            output: output,
            error: resultError,
            partial: _partialFailed ? {
                failed: _failedLabels,
                unfinished: _runningLabels,
                skipped: _skippedLabels,
                total: _allNodes.length,
                completed: _doneCount,
            } : undefined,
            meta: meta,
            phaseRecords: phaseRecords,
            logs: logs,
            agentCount: globalThis._agentCount,
            agentGraph: {
                nodes: globalThis._agentCalls,
                edges: globalThis._dagEdges,
                retryEvents: globalThis._retryEvents,
                compressionWarnings: globalThis._compressionWarnings,
            },
            budget: {
                total: budget.total,
                spent: _budgetSpent,
                modelSpent: _budgetModelSpent,
            },
        };

        // 2026-11-01: 顶层 output 兜底 —— 把 undefined 转成空字符串，
        // 让 Python 侧 WorkflowResult.output 至少拿到 ""（不再是键被整段丢）。
        if (resultPayload.output === undefined) resultPayload.output = "";
        await writeFile(RESULT_FILE, JSON.stringify(resultPayload, null, 2));
        console.log('[Bridge] Done!');
    } catch (e) {
        console.error('[Bridge] Error:', e);
        await writeFile(RESULT_FILE, JSON.stringify({
            success: false,
            error: String(e),
            stack: e.stack,
        }, null, 2));
    }
}

main().finally(() => process.stdin?.destroy());
