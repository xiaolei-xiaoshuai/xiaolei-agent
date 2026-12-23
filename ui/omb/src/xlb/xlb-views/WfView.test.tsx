import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import {
  WfView,
  pickLeader,
  wfLevels,
  wfMembers,
  wfStatusCounts,
  wfStatusMeta,
} from "./WfView";
import type { XlbWfNode, XlbWorkflowRun, XlbWorkflowRuns } from "../xlb-api";

/**
 * WfView cc-haha 只读画布守卫（2026-10-25）。
 * 纯函数直测（状态归一/计数/fan-in leader/拓扑分层/成员）+
 * 静态渲染锁（空态文案、统计行、任务卡、JS 源码按钮）+
 * XlbShell 接线字符串守卫（ViewId "wf" + <WfView 渲染行 + workflowRuns 取数）。
 */
const mkNode = (label: string, status?: string, extra: Partial<XlbWfNode> = {}): XlbWfNode =>
  ({ label, status, prompt: `${label} 分析`, model: "agnes/agnes-3.0-flash", ...extra });
const GRP = { nodes: [mkNode("arch", "done"), mkNode("fe", "done"), mkNode("final", "done")],
               edges: [{ from: "arch", to: "final" }, { from: "fe", to: "final" }] };
const mkRun = (r: Partial<XlbWorkflowRun>): XlbWorkflowRun => ({
  ts: 1750000000, ts_iso: "2026-10-25T10:00:00", label: "实验特征", success: true,
  elapsed: 42, agent_count: 3, script: "export const meta = {};",
  agent_graph: GRP, phases: [], model_records: {}, budget: {}, session_id: "", path: "", ...r,
});

describe("wfStatusMeta / wfStatusCounts", () => {
  it("状态词表归一（done/error/skipped/running/未知）", () => {
    expect(wfStatusMeta("done").cls).toBe("done");
    expect(wfStatusMeta("success").label).toBe("完成");
    expect(wfStatusMeta("error").cls).toBe("failed");
    expect(wfStatusMeta("skipped_upstream").cls).toBe("skipped");
    expect(wfStatusMeta("running").barPct).toBe(60);
    expect(wfStatusMeta(undefined).cls).toBe("unknown");
  });
  it("计数只算四类 + total 全量", () => {
    const c = wfStatusCounts([mkNode("a", "done"), mkNode("b", "error"), mkNode("c", "skipped"), mkNode("d"), mkNode("e", "running")]);
    expect(c).toEqual({ done: 1, failed: 1, skipped: 1, running: 1, total: 5 });
  });
});

describe("pickLeader / wfMembers", () => {
  it("fan-in 收敛节点 = leader（入边最多）", () => {
    expect(pickLeader(GRP.nodes, GRP.edges)).toBe("final");
    expect(wfMembers(GRP.nodes, "final").map((n) => n.label)).toEqual(["arch", "fe"]);
  });
  it("无边 → 无 leader, 全员成员（全并行）", () => {
    const ns = [mkNode("a"), mkNode("b")];
    expect(pickLeader(ns, [])).toBeNull();
    expect(wfMembers(ns, null)).toHaveLength(2);
  });
});

describe("wfLevels", () => {
  it("起点层 0 + 依赖层 1, 悬空边不崩", () => {
    const lv = wfLevels(GRP.nodes, [...GRP.edges, { from: "ghost", to: "final" }]);
    expect(lv[0]?.map((n) => n.label)).toEqual(["arch", "fe"]);
    expect(lv[1]?.map((n) => n.label)).toEqual(["final"]);
  });
  it("环不死循环（a→b→a）", () => {
    const ns = [mkNode("a"), mkNode("b")];
    const lv = wfLevels(ns, [{ from: "a", to: "b" }, { from: "b", to: "a" }]);
    expect(lv.flat()).toHaveLength(2);
  });
});

describe("WfView 渲染（纯查看: 无增改入口）", () => {
  it("无快照 → 空态文案", () => {
    const data: XlbWorkflowRuns = { has_data: false, runs: [], note: "还没有" };
    const html = renderToStaticMarkup(createElement(WfView, { data, loading: false }));
    expect(html).toContain("还没有 JS 编排运行");
  });
  it("有快照 → 统计行 + leader 卡 + 任务卡 + 源码按钮（零编辑入口）", () => {
    const data: XlbWorkflowRuns = { has_data: true, runs: [mkRun({})] };
    const html = renderToStaticMarkup(createElement(WfView, { data, loading: false }));
    expect(html).toContain("实验特征"); // 统计行 label
    expect(html).toContain("收尾归并"); // leader 卡
    expect(html).toContain("#1 arch"); // 任务卡
    expect(html).toContain("起点 ←"); // 依赖行
    expect(html).toContain("查看 JS 源码"); // 只读源码查看
    expect(html).not.toContain("重放"); // 只读面板不许有编辑类入口
  });
  it("运行 pill 成败符号跟 success 走（失败运行必须 ✗, 2026-10-25 目测根因）", () => {
    const ok = renderToStaticMarkup(createElement(WfView, { data: { has_data: true, runs: [mkRun({})] }, loading: false }));
    expect(ok).toMatch(/实验特征.*✓3 agents/s); // 成功 run pill
    const fail = renderToStaticMarkup(createElement(WfView, {
      data: { has_data: true, runs: [mkRun({ success: false, error: "missing_deliverable" })] }, loading: false,
    }));
    expect(fail).toMatch(/实验特征.*✗3 agents/s);
    expect(fail).toContain("missing_deliverable"); // 失败原因必须出现在统计行
  });
});

describe("XlbShell 接线（源文件字符串守卫）", () => {
  it("ViewId wf + WfView 渲染行 + workflowRuns 取数三处齐", () => {
    const src = readFileSync("src/xlb/XlbShell.tsx", "utf-8"); // CWD 相对（vitest 在 ui/omb 根跑）
    expect(src).toContain('"pulse" | "dag" | "wf"');
    expect(src).toMatch(/<WfView[^>]*wfRuns/);
    expect(src).toContain("api.workflowRuns(3)");
  });
});
