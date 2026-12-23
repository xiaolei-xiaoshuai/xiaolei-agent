export const meta = {
  name: "js-e2e-chess-mini",
  description: "E2E: 3 节点 DAG(arch→impl→integrate) 各调 agent() 写桌面产物, 验证 JS 多 Agent 链路哪端有问题",
  phases: [
    { title: "接口契约", detail: "arch 节点产出模块导出名清单" },
    { title: "实现+组装", detail: "impl 写引擎+集成 HTML, 锁定 arch 清单的导出名" },
  ],
};

export default async function() {
  const results = await $dag({
    arch: {
      task: async () =>
        await agent(
          "为『桌面国际象棋小游戏』定一份严格的模块导出接口清单，用 write_file 写入 ~/Desktop/chess_e2e/接口清单_contract.md。" +
            "清单必须包含：1) 两个 JS 模块文件名（engine.js、ui.js）；2) 每个模块在浏览器全局暴露的确切变量名（例如 window.ChessEngine、window.ChessUI），逐条列明接口函数名（createBoard/applyMove/undoMove/render 等）；" +
            "3) 集成 HTML 如何按序加载并校验这些全局名。用不超过 300 字。",
          { label: "arch", role: "architect", timeout: 300 },
        ),
    },
    impl: {
      depends: ["arch"],
      task: async (ctx) =>
        await agent(
          `接口清单：「${ctx.arch}」\n用 write_file 完成两件事：\n` +
            `1) 写 ~/Desktop/chess_e2e/engine.js（纯逻辑：8x8 棋盘、初始布局、一个至少支持兵的合法走法生成、applyMove/undoMove，浏览器全局名严格按清单）；\n` +
            `2) 写 ~/Desktop/chess_e2e/index.html（加载 engine.js，渲染棋盘，点击落子，按清单的全局名校验模块存在，缺失则页面显示错误提示）。\n` +
            "用不超过 200 字总结你写了什么、模块全局名是什么。",
          { label: "impl", role: "coder", timeout: 400 },
        ),
    },
    integrate: {
      depends: ["impl"],
      task: async (ctx) =>
        await agent(
          `实现结果：「${ctx.impl}」\n` +
            "用 execute_shell 列 ~/Desktop/chess_e2e/ 目录确认 engine.js 与 index.html 都存在；" +
            "再用 read_file 抽查 index.html 是否引用了清单约定的全局名。" +
            "最后用 write_file 写 ~/Desktop/chess_e2e/验证报告_verify.md，逐条列出：文件是否存在、全局名是否匹配、发现的任何不一致。用不超过 200 字。",
          { label: "integrate", role: "qa", timeout: 300 },
        ),
    },
  });

  const summary = [
    "===== E2E chess-mini 汇总 =====",
    `[arch] ${results.arch}`,
    `[impl] ${results.impl}`,
    `[integrate] ${results.integrate}`,
    `DAG 边: ${JSON.stringify(globalThis._dagEdges ?? [])}`,
    `agent 调用: ${(globalThis._agentCalls ?? []).length}`,
  ].join("\n");
  console.log(summary);
  return {
    summary,
    arch: results.arch,
    impl: results.impl,
    integrate: results.integrate,
  };
}
