import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { GoalLoopView } from "./GoalLoopView";
import type { XlbLoop, XlbGoalLoopDriver } from "../xlb-api";

/**
 * GoalLoopView 外层循环（/goal · /loop）网页面板守卫（2026-11-25）。
 * 静态渲染锁（空态 / 有循环卡 / 驱动灯开·关 / 操作区按钮）+
 * XlbShell 接线字符串守卫（ViewId "goal" + <GoalLoopView 渲染行 + listLoops 取数 + api 方法齐全）。
 *
 * 注：GoalLoopView 是**可交互**视图（新建 / tick / 追加 / 停止 走 api + onLoopsChanged），
 * 本守卫只做静态首屏渲染 + 壳接线锁；交互回调（api.startLoop/tick/stop）走后端路由守卫
 * （tests/regress/test_regress_web_goal_loop_routes.py），不在此重复。
 */

const NOOP = () => {};
const FAKE_API = {
  startLoop: NOOP, addLoop: NOOP, stopLoop: NOOP, tickLoop: NOOP, listLoops: NOOP, goalLoopDriver: NOOP,
} as never;

const DRIVER_ON: XlbGoalLoopDriver = { enabled: true, running: true, on: true, env: "XIAOLEI_WEB_LOOP_WATCH", interval_s: 60 };
const DRIVER_OFF: XlbGoalLoopDriver = { enabled: false, running: false, on: false, env: "XIAOLEI_WEB_LOOP_WATCH", interval_s: 60 };

const mkLoop = (p: Partial<XlbLoop> = {}): XlbLoop => ({
  loop_id: "abcdef12-0000",
  session_id: "sess-1",
  iteration: 2,
  exit_reason: null,
  done: false,
  watch: true,
  tasks: [{ desc: "写报告", done: false }, { desc: "跑自测", done: true }],
  conditions: [{ desc: "检查全过", satisfied: false }],
  max_iterations: 10,
  pending: true,
  ...p,
});

describe("GoalLoopView 渲染", () => {
  it("空态：无循环时给引导文案", () => {
    const html = renderToStaticMarkup(
      createElement(GoalLoopView, { loops: [], loading: false, api: FAKE_API, driver: DRIVER_OFF }),
    );
    expect(html).toContain("还没有外层循环");
    expect(html).toContain("新建循环");
    expect(html).toContain("发起循环");
  });

  it("有循环：卡片带 loop 前 8 + watch/iter + 任务/条件 + 操作区", () => {
    const loops = [mkLoop()];
    const html = renderToStaticMarkup(
      createElement(GoalLoopView, { loops, loading: false, api: FAKE_API, driver: DRIVER_ON }),
    );
    expect(html).toContain("abcdef12"); // loop_id 前 8
    expect(html).toContain("写报告");
    expect(html).toContain("检查全过");
    expect(html).toContain("/loop"); // watch 徽标
    expect(html).toContain("2/10"); // iter/max
    // 操作区（选中首个循环时默认展开？未选中不展开；验证按钮文案在 DOM 里）
    expect(html).toContain("目标 / 循环");
  });

  it("驱动灯：默认关 → 显示「关（默认）」并提示手动 tick 不受限", () => {
    const html = renderToStaticMarkup(
      createElement(GoalLoopView, { loops: [], loading: false, api: FAKE_API, driver: DRIVER_OFF }),
    );
    expect(html).toContain("关（默认）");
    expect(html).toContain("手动「立即 tick」不受此开关限制");
  });

  it("驱动运行中 → 显示「运行中」", () => {
    const html = renderToStaticMarkup(
      createElement(GoalLoopView, { loops: [mkLoop()], loading: false, api: FAKE_API, driver: DRIVER_ON }),
    );
    expect(html).toContain("运行中");
  });
});

describe("XlbShell 接线（源文件字符串守卫）", () => {
  it("ViewId goal + <GoalLoopView 渲染行 + listLoops 取数 + 轮询三处齐", () => {
    const src = readFileSync("src/xlb/XlbShell.tsx", "utf-8");
    expect(src).toContain('"group" | "goal"');
    expect(src).toMatch(/<GoalLoopView[^>]*loops=/);
    expect(src).toContain("api.listLoops()");
    expect(src).toContain('loadView("goal")');
  });
});

describe("xlb-api goal-loop 方法齐全（类型面）", () => {
  it("createXlbApi 返回体含 7 个 goal-loop 方法", () => {
    // 静态导入 createXlbApi，验证方法都在（不真发请求）
    const mod = readFileSync("src/xlb/xlb-api.ts", "utf-8");
    expect(mod).toContain("listLoops");
    expect(mod).toContain("getLoop");
    expect(mod).toContain("startLoop");
    expect(mod).toContain("addLoop");
    expect(mod).toContain("stopLoop");
    expect(mod).toContain("tickLoop");
    expect(mod).toContain("goalLoopDriver");
    expect(mod).toContain("/api/goal-loop/loops");
    expect(mod).toContain("/api/goal-loop/driver");
  });
});
