import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { DagView, buildReplayMessage, buildRunGraph, pickReplaySession } from "./DagView";
import { fitView } from "./dag-layout";
import type { XlbOrchestrate, XlbOrchRun } from "../xlb-api";
import type { XlbSession } from "../../../../xiaolei-protocol/protocol";

/**
 * DagView 多列 DAG 渲染守卫（2026-10-24 depends_on 入账本）。
 * 真数据要等新版 orchestrate 跑一次（账本 tool_args 记 depends_on），
 * 这里直接喂含 edges 的假数据锁渲染行为：
 * ① 有边 → 拓扑层标签 + 节点卡 "依赖 ← x" 行 + 注脚"真重建"；
 * ② 旧账本无边 + deps_known=false → 单列 + "deps 未落账" 注脚（不崩不画假边）；
 * ③ 全并行（无边但 deps_known=true）→ "本次编排无依赖边" 注脚；
 * ④ 空数据 → EmptyState 文案。
 */
const mkRun = (r: Partial<XlbOrchRun>): XlbOrchRun => ({
  ts: "2026-10-24T10:00:00", session_id: "abcd1234", task: "t", success: true,
  tasks: [], edges: [], ...r,
});

describe("DagView", () => {
  it("有依赖边时按拓扑层多列铺 + 节点卡显示依赖行", () => {
    const data: XlbOrchestrate = {
      has_data: true,
      ts: Date.now() / 1000,
      runs: [mkRun({
        tasks: [
          { id: "a", state: "completed", summary: "A" },
          { id: "b", state: "completed", summary: "B" },
          { id: "c", state: "running", summary: "C" },
        ],
        edges: [
          { from: "a", to: "b" },
          { from: "a", to: "c" },
          { from: "b", to: "c" },
        ],
        deps_known: true,
      })],
    };
    const html = renderToStaticMarkup(createElement(DagView, { data, loading: false }));
    expect(html).toContain("起点（无依赖）");
    expect(html).toContain("第 1 层");
    expect(html).toContain("依赖 ← a");
    expect(html).toContain("3 条依赖边");
  });

  it("旧账本无 tool_args → deps_known=false 注脚（不画假边、不崩）", () => {
    const data: XlbOrchestrate = {
      has_data: true,
      ts: Date.now() / 1000,
      runs: [mkRun({
        tasks: [{ id: "solo", state: "completed", summary: "S" }],
        edges: [],
        deps_known: false,
      })],
    };
    const html = renderToStaticMarkup(createElement(DagView, { data, loading: false }));
    expect(html).toContain("deps 未落账");
    expect(html).not.toContain("依赖 ← ");
  });

  it("全并行（无 edge 但 deps 已知）→ 无依赖边注脚", () => {
    const data: XlbOrchestrate = {
      has_data: true,
      ts: Date.now() / 1000,
      runs: [mkRun({
        tasks: [
          { id: "p1", state: "completed", summary: "" },
          { id: "p2", state: "completed", summary: "" },
        ],
        edges: [],
        deps_known: true,
      })],
    };
    const html = renderToStaticMarkup(createElement(DagView, { data, loading: false }));
    expect(html).toContain("本次编排无依赖边");
  });

  it("空数据 → EmptyState 文案", () => {
    const data: XlbOrchestrate = {
      has_data: false,
      runs: [],
      note: "账本里还没有 orchestrate 记录",
      ts: Date.now() / 1000,
    };
    const html = renderToStaticMarkup(createElement(DagView, { data, loading: false }));
    expect(html).toContain("账本里还没有 orchestrate 记录");
  });

  it("边引用未执行任务 → 幽灵节点补位（不计入完成口径）", () => {
    const data: XlbOrchestrate = {
      has_data: true,
      ts: Date.now() / 1000,
      runs: [mkRun({
        tasks: [{ id: "A", state: "error", summary: "A 失败" }],
        edges: [{ from: "A", to: "B" }],
        deps_known: true,
      })],
    };
    const html = renderToStaticMarkup(createElement(DagView, { data, loading: false }));
    expect(html).toContain("B"); // 幽灵节点在 DAG 里
    expect(html).toContain("未执行"); // 徽章 + 补位摘要
    expect(html).toContain("+ 1 未执行"); // 头部口径分离
    expect(html).toContain("0/1"); // 完成数仍只算 run.tasks
  });

  it("长摘要节点卡截断 120 字 + 「看详情 →」跳转（详情卡截断提示）", () => {
    const long = "x".repeat(300);
    const data: XlbOrchestrate = {
      has_data: true,
      ts: Date.now() / 1000,
      runs: [mkRun({
        tasks: [{ id: "long", state: "completed", summary: long }],
        deps_known: true,
      })],
    };
    const html = renderToStaticMarkup(createElement(DagView, { data, loading: false }));
    expect(html).toContain("看详情 →"); // 节点卡跳转按钮
    expect(html).toContain("x".repeat(120) + "…"); // 节点卡截 120 字（不外溢全文）
    expect(html).toContain(long.slice(0, 200)); // 详情卡（默认选中该节点）全文在位
  });

  it("截断摘要 + api → 详情卡「查看全文」按钮；无 api → 回退指路账本文案", () => {
    const data: XlbOrchestrate = {
      has_data: true,
      ts: Date.now() / 1000,
      runs: [mkRun({
        tasks: [{ id: "t", state: "completed", summary: "y".repeat(5000) + "…" }],
        deps_known: true,
      })],
    };
    const withApi = renderToStaticMarkup(
      createElement(DagView, {
        data,
        loading: false,
        api: {
          orchestrateRun: () => Promise.resolve({ found: true, ts: "", session_id: "", content: "" }),
          listSessions: () => Promise.resolve([]),
          createSession: () => Promise.resolve({} as XlbSession),
          sendChat: () => Promise.resolve({ started: true, sid: "" }),
        },
      }),
    );
    expect(withApi).toContain("查看全文"); // 按钮在位
    expect(withApi).toContain("点「查看全文」展开账本原文"); // 截断注脚（主 UI 口径）
    const noApi = renderToStaticMarkup(createElement(DagView, { data, loading: false }));
    expect(noApi).not.toContain("查看全文"); // 样张页（无 api）降级
    expect(noApi).toContain("完整正文见账本 role=tool 行"); // 回退文案
  });

  it("「复制任务描述」按钮：run.task 存在时在位；空 task 不渲染", () => {
    const withTask = renderToStaticMarkup(
      createElement(DagView, {
        data: {
          has_data: true, ts: Date.now() / 1000,
          runs: [mkRun({ task: "重放这条任务描述", tasks: [], deps_known: true })],
        },
        loading: false,
      }),
    );
    expect(withTask).toContain("复制任务描述");
    const noTask = renderToStaticMarkup(
      createElement(DagView, {
        data: {
          has_data: true, ts: Date.now() / 1000,
          runs: [mkRun({ task: "", tasks: [], deps_known: true })],
        },
        loading: false,
      }),
    );
    expect(noTask).not.toContain("复制任务描述");
  });

  it("重放指令模板：任务描述逐字保留 + 确定性框定语（纯函数守卫）", () => {
    const msg = buildReplayMessage({ ts: "2026-10-24T13:57:18", task: "做 X 并汇报" });
    expect(msg).toContain("做 X 并汇报");
    expect(msg).toContain("2026-10-24T13:57:18");
    expect(msg).toContain("不要改写任务描述");
  });

  it("「重放此编排」按钮：api 齐四法在位；无 api（样张）不渲染", () => {
    const data: XlbOrchestrate = {
      has_data: true,
      ts: Date.now() / 1000,
      runs: [mkRun({ task: "重放这条", deps_known: true })],
    };
    const fakeSession: XlbSession = {
      id: "s1", messages: [], model: "m", auto_approve: true,
      status: "idle", created: 1,
    } as XlbSession;
    const sendChat = vi.fn(() => Promise.resolve({ started: true, sid: "s1" }));
    const withApi = renderToStaticMarkup(
      createElement(DagView, {
        data,
        loading: false,
        api: {
          orchestrateRun: () => Promise.resolve({ found: true, ts: "", session_id: "", content: "" }),
          listSessions: () => Promise.resolve([fakeSession]),
          createSession: () => Promise.resolve(fakeSession),
          sendChat,
        },
      }),
    );
    expect(withApi).toContain("重放此编排");
    expect(withApi).toContain("复制任务描述"); // 与复制按钮并存
    const noApi = renderToStaticMarkup(createElement(DagView, { data, loading: false }));
    expect(noApi).not.toContain("重放此编排"); // 样张页（无 api）降级
    expect(sendChat).not.toHaveBeenCalled(); // 静态渲染不触发副作用
  });

  it("declared 幽灵补位：声明了但未执行的 task 进图（2026-10-25 全链路复验: 6d894b0c B 被拦不可见）", () => {
    const run: XlbOrchRun = {
      ts: "2026-10-25T09:18:46", session_id: "6d894b0c", task: "重放", success: false,
      tasks: [{ id: "A", state: "error", summary: "轮次耗尽" }],
      edges: [], deps_known: false,
      declared: ["A", "B"],
    };
    const g = buildRunGraph(run);
    const b = g.allTasks.find((t) => t.id === "B");
    expect(b?.state).toBe("planned");
    expect(b?.summary).toContain("声明了但未执行");
    expect(g.doneCount).toBe(0); // 幽灵不计入完成口径
    // 边已引用 B（旧口径幽灵）→ declared 不重复补
    const run2: XlbOrchRun = { ...run, edges: [{ from: "A", to: "B" }] };
    expect(buildRunGraph(run2).allTasks.filter((t) => t.id === "B")).toHaveLength(1);
    // 旧后端无 declared 字段 → 不补位（降级不崩）
    const run3: XlbOrchRun = { ...run, declared: undefined };
    expect(buildRunGraph(run3).allTasks).toHaveLength(1);
  });

  it("pickReplaySession：updated 优先于 created 排序；updated 缺失 fallback created；空表返回空串", () => {
    const rows = [
      { id: "old", created: 100, updated: 500 },
      { id: "new", created: 200, updated: 400 },
      { id: "legacy", created: 300 }, // 无 updated（旧后端）→ 按 created
    ];
    expect(pickReplaySession(rows)).toBe("old"); // updated 500 最大
    expect(pickReplaySession(rows.filter((r) => r.id !== "old"))).toBe("new"); // 无 old 后 new(400) > legacy fallback created(300)
    expect(pickReplaySession([])).toBe("");
  });
});

/** fitView 是 DagView 首帧画布 fit 的唯一来源（DagView.tsx useLayoutEffect，runKey 变化时重算）。
 * 世界盒 scale 必须永远落在 [0.35, 1]，防止回归出现 < 0.35 的首帧缩放（zoomAt 的 minScale=0.2
 * 只用于用户后续手动缩放，不影响首帧 fit）。 */
describe("fitView 首帧缩放下限（scale ∈ [0.35, 1]）", () => {
  it("内容小于视口 → scale 夹到 1（仍在 [0.35, 1] 内）", () => {
    const v = fitView(100, 100, 800, 600);
    expect(v.scale).toBe(1);
    expect(v.scale).toBeGreaterThanOrEqual(0.35);
    expect(v.scale).toBeLessThanOrEqual(1);
  });

  it("内容略大于视口 → scale 在 (0.35, 1) 之间，不低于下限", () => {
    const v = fitView(2000, 1500, 800, 600);
    expect(v.scale).toBeGreaterThanOrEqual(0.35);
    expect(v.scale).toBeLessThanOrEqual(1);
    expect(v.scale).toBeLessThan(1);
  });

  it("内容远大于视口 → scale 命中 0.35 下限，不再更低", () => {
    const v = fitView(10000, 10000, 800, 600);
    expect(v.scale).toBe(0.35);
  });

  it("非法尺寸（0/负）→ 恒等视图 scale=1，不崩", () => {
    expect(fitView(0, 100, 800, 600).scale).toBe(1);
    expect(fitView(100, 0, 800, 600).scale).toBe(1);
    expect(fitView(100, 100, 0, 600).scale).toBe(1);
    expect(fitView(100, 100, 800, 0).scale).toBe(1);
  });
});
