export const meta = {
  name: "js-dag-arch-analysis",
  description: "验证 $dag 对象字典形状 + agent() IPC 回 Python 的 JS 多 Agent 协作链路",
  phases: [
    { title: "架构分析", detail: "arch 节点调 agent 分析 bridge.mjs $dag 原语" },
    { title: "并行审查", detail: "dev/test 节点 depends arch, 同层并行" },
  ],
};

export default async function() {
  // 对象字典形状（对齐 bridge.mjs $dag 真实 API：Object.keys 拿节点名，spec.depends/spec.task）
  const results = await $dag({
    arch: {
      task: async () =>
        await agent(
          "用不超过 150 字说明：小雷版 agent 项目里 core/multi_agent_v2/workflow/bridge.mjs 的 $dag 原语（拓扑并行 + 依赖结果注入 + 级联短路）与 agent() IPC 回 Python orchestrator.AgentPool 的多 Agent 协作机制。",
          { label: "arch", role: "architect", timeout: 300 },
        ),
    },
    dev: {
      depends: ["arch"],
      task: async (ctx) =>
        await agent(
          `基于架构结论：「${ctx.arch}」，用不超过 150 字做实现审查：指出 $dag 调度、agent() 调用、并发/依赖等待三处实现要点与潜在风险（节点入参形式、错误传播、超时）。`,
          { label: "dev", role: "reviewer", timeout: 300 },
        ),
    },
    test: {
      depends: ["arch"],
      task: async (ctx) =>
        await agent(
          `基于架构结论：「${ctx.arch}」，用不超过 150 字给出测试覆盖建议：$dag 根节点并发、依赖串行、_dagEdges/_agentCalls 记录、异常中断等场景应覆盖的用例。`,
          { label: "test", role: "qa", timeout: 300 },
        ),
    },
    report: {
      depends: ["dev", "test"],
      task: async (ctx) =>
        await agent(
          `汇总 dev 与 test 两个上游节点结论，用不超过 200 字给出「JS 多 Agent 协作机制总结」。\n[dev]\n${ctx.dev}\n[test]\n${ctx.test}`,
          { label: "report", role: "summarizer", timeout: 300 },
        ),
    },
  });

  const summary = [
    "===== $dag 协作图汇总 =====",
    `[arch] ${results.arch}`,
    `[dev ] ${results.dev}`,
    `[test] ${results.test}`,
    `[report] ${results.report}`,
    "----- 协作图元数据 -----",
    `节点: arch -> dev/test(并行) -> report`,
    `DAG 边: ${JSON.stringify(globalThis._dagEdges ?? [])}`,
    `agent 调用次数: ${(globalThis._agentCalls ?? []).length}`,
  ].join("\n");

  console.log(summary);
  return { summary, arch: results.arch, dev: results.dev, test: results.test, report: results.report };
}
