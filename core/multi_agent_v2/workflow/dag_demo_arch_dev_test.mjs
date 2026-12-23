// dag_demo_arch_dev_test.mjs
// 演示 $dag 原语：arch(架构分析) → dev(实现审查) / test(测试覆盖)
// dev 与 test 均 depends arch；arch 的 task 调用 agent()
// 每个 agent 输出限 200 字以内

export default async function ({ $dag, agent }) {
  const result = await $dag({
    nodes: [
      {
        id: "arch",
        // arch 节点：调用 agent() 做架构分析，输出限 200 字
        task: async () => {
          const out = await agent({
            role: "architect",
            prompt:
              "分析本项目 core/multi_agent_v2 的多 Agent 编排架构：" +
              "说明 js_workflow.py 与 bridge.mjs 的协作关系，以及 $dag 原语如何调度 agent()。" +
              "输出不超过 200 字。",
            maxTokens: 400,
          });
          return String(out).slice(0, 200);
        },
      },
      {
        id: "dev",
        // dev 节点：依赖 arch，审查实现细节
        depends: ["arch"],
        task: async (ctx) => {
          const archBrief = ctx.results?.arch ?? "";
          const out = await agent({
            role: "developer",
            prompt:
              `基于架构分析结论【${archBrief}】，审查 js_workflow.py 的实现要点：` +
              "节点调度、依赖解析、agent() 调用桥接方式。输出不超过 200 字。",
            maxTokens: 400,
          });
          return String(out).slice(0, 200);
        },
      },
      {
        id: "test",
        // test 节点：依赖 arch，评估测试覆盖
        depends: ["arch"],
        task: async (ctx) => {
          const archBrief = ctx.results?.arch ?? "";
          const out = await agent({
            role: "qa",
            prompt:
              `基于架构分析结论【${archBrief}】，评估该编排机制的测试覆盖：` +
              "DAG 拓扑、并发分支、失败重试、agent() 超时。输出不超过 200 字。",
            maxTokens: 400,
          });
          return String(out).slice(0, 200);
        },
      },
    ],
    // 并发执行互不依赖的 dev 与 test
    concurrency: 2,
  });

  // 汇总
  return {
    arch: result.arch,
    dev: result.dev,
    test: result.test,
    summary:
      `架构：${result.arch}\n` +
      `实现审查：${result.dev}\n` +
      `测试覆盖：${result.test}`,
  };
}
