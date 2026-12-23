/**
 * $dag 三节点编排示例 — 多 Agent JS 协作
 *
 * 运行方式（由 js_workflow.py 的 JS 运行时注入 $dag / agent 原语）：
 *   python -m core.multi_agent_v2.workflow.js_workflow dag_demo.js
 *
 * 图结构：
 *        arch (agent 调用)
 *        /            \
 *     dev            test
 *
 * 语义：
 *   - $dag(nodes) 声明式建图，节点字段 { id, depends, task }
 *   - depends 为已声明节点 id 的数组，空数组/缺省 = 根节点
 *   - task 是 async 函数，入参为 { deps }，deps 是上游节点结果映射
 *   - 同层无依赖关系的节点并发执行；有依赖的等待上游完成
 *   - 每条边写入 globalThis._dagEdges，供协作图可视化
 */

const LIMIT = 200; // 每个 agent 输出上限（字）

/** 统一裁剪到 200 字，保证下游 prompt 不被撑爆 */
function clamp(text) {
  const s = String(text ?? "").replace(/\s+/g, " ").trim();
  return s.length > LIMIT ? s.slice(0, LIMIT) + "…" : s;
}

const result = await $dag([
  // ── 节点 1: 架构分析（根节点，调用 agent()）────────────────────
  {
    id: "arch",
    depends: [],
    task: async () => {
      const out = await agent({
        role: "architect",
        prompt: [
          "分析本项目 core/multi_agent_v2/workflow 下的多 Agent JS 编排机制：",
          "js_workflow.py 如何注入 JS 运行时、bridge.mjs 如何桥接 $dag 与 agent 原语、",
          "DAG 调度（依赖解析/并发/结果回传）的关键设计。",
          "只输出结论要点，200 字以内。",
        ].join(""),
      });
      return clamp(out);
    },
  },

  // ── 节点 2: 实现审查（依赖 arch）──────────────────────────────
  {
    id: "dev",
    depends: ["arch"],
    task: async ({ deps }) => {
      const out = await agent({
        role: "code-reviewer",
        prompt: [
          "基于以下架构分析结论，审查该 JS 编排机制的实现质量：",
          "关注错误处理、超时、并发安全、结果传递、可扩展性。",
          "架构结论：",
          deps.arch,
          "只输出结论要点，200 字以内。",
        ].join("\n"),
      });
      return clamp(out);
    },
  },

  // ── 节点 3: 测试覆盖（依赖 arch）──────────────────────────────
  {
    id: "test",
    depends: ["arch"],
    task: async ({ deps }) => {
      const out = await agent({
        role: "qa-engineer",
        prompt: [
          "基于以下架构分析结论，评估该 JS 编排机制的测试覆盖：",
          "应覆盖 DAG 拓扑排序、环检测、依赖失败传播、并发节点隔离、结果聚合。",
          "架构结论：",
          deps.arch,
          "只输出结论要点，200 字以内。",
        ].join("\n"),
      });
      return clamp(out);
    },
  },
]);

// ── 汇总 ────────────────────────────────────────────────────────
const summary = [
  "========== 多 Agent JS 编排分析汇总 ==========",
  "",
  "【arch · 架构分析】",
  result.arch,
  "",
  "【dev · 实现审查】",
  result.dev,
  "",
  "【test · 测试覆盖】",
  result.test,
  "",
  "【DAG 边】",
  (globalThis._dagEdges || []).map((e) => `${e.from} -> ${e.to}`).join(", ") || "(none)",
].join("\n");

console.log(summary);
return summary;
