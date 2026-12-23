/**
 * dag_arch_dev_test.mjs — 三节点 DAG 编排示例
 *
 * 图结构:
 *        arch (架构分析, 调 agent())
 *        /    \
 *     dev      test   (均 depends: ['arch'])
 *
 * 运行: python -m core.multi_agent_v2.workflow.js_workflow dag_arch_dev_test.mjs
 *
 * 说明 (与 bridge.mjs 的 $dag 原语对齐):
 *  - $dag(nodes) 接受节点数组, 每项 { id, depends, task }
 *  - task 是 async ({ deps }) => any, deps 为上游节点结果映射 (key = 上游 id)
 *  - 同层无依赖节点并发; 有依赖者等待上游
 *  - 每条边写入 globalThis._dagEdges, agent 调用写入 globalThis._agentCalls
 */

const LIMIT = 200;

/** 裁剪到 200 字以内 */
function clamp(s, limit = LIMIT) {
  const t = String(s ?? '').replace(/\s+/g, ' ').trim();
  return t.length > limit ? t.slice(0, limit - 1) + '…' : t;
}

// ── 节点任务 ────────────────────────────────────────────────

/** arch: 架构分析 —— 唯一调用 agent() 的节点 */
async function archTask({ deps, agent }) {
  const out = await agent(
    '请用不超过200字分析：一个基于 DAG 的多 Agent JS 编排系统（Python 侧 js_workflow.py 负责加载执行 .mjs 脚本，' +
      'JS 侧 bridge.mjs 提供 $dag 原语声明节点与依赖、agent() 派生子 Agent、_dagEdges/_agentCalls 记录协作图）。' +
      '请说明它的核心分层与协作机制。',
    { label: 'arch', role: 'architect', maxTokens: 400 }
  );
  return clamp(out);
}

/** dev: 实现审查 —— 依赖 arch */
async function devTask({ deps, agent }) {
  const arch = deps.arch ?? '';
  const out = await agent(
    `基于架构结论：「${arch}」，请用不超过200字做实现审查：指出 bridge.mjs 中 $dag 调度、agent() 调用、` +
      '并发/依赖等待三处的实现要点与潜在风险（如节点入参形式、错误传播、超时）。',
    { label: 'dev', role: 'reviewer', maxTokens: 400 }
  );
  return clamp(out);
}

/** test: 测试覆盖 —— 依赖 arch */
async function testTask({ deps, agent }) {
  const arch = deps.arch ?? '';
  const out = await agent(
    `基于架构结论：「${arch}」，请用不超过200字给出测试覆盖建议：针对 $dag 的根节点并发、依赖串行、` +
      '边记录(_dagEdges)、agent 调用记录(_agentCalls)、异常中断等场景，列出应覆盖的用例。',
    { label: 'test', role: 'qa', maxTokens: 400 }
  );
  return clamp(out);
}

// ── DAG 声明 ───────────────────────────────────────────────

const nodes = [
  { id: 'arch', depends: [], task: archTask },
  { id: 'dev', depends: ['arch'], task: devTask },
  { id: 'test', depends: ['arch'], task: testTask },
];

// ── 执行 + 汇总 ─────────────────────────────────────────────

const results = await $dag(nodes);

const summary = [
  '===== DAG 编排汇总 =====',
  `[arch 架构分析] ${clamp(results.arch)}`,
  `[dev  实现审查] ${clamp(results.dev)}`,
  `[test 测试覆盖] ${clamp(results.test)}`,
  '----- 协作图 -----',
  `节点: ${nodes.map((n) => n.id).join(' → ')}`,
  `边: ${JSON.stringify(globalThis._dagEdges ?? [])}`,
  `agent 调用: ${(globalThis._agentCalls ?? []).length} 次`,
].join('\n');

console.log(summary);
globalThis.__dagSummary = summary;
