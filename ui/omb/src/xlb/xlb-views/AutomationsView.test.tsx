import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { AutomationsView } from "./AutomationsView";
import type { XlbSchedule, XlbScheduleDriver, XlbWebhook } from "../xlb-api";

/**
 * AutomationsView 自动化面板守卫（2026-11-26）。
 * 静态渲染锁（空态 / 计划卡 / webhook 卡 / 调度器驱动灯）+
 * XlbShell 接线字符串守卫 + xlb-api 方法齐全。
 */
const NOOP = () => {};
const FAKE_API = {
  listSchedules: NOOP, addSchedule: NOOP, removeSchedule: NOOP, enableSchedule: NOOP, scheduleDriver: NOOP,
  listWebhooks: NOOP, addWebhook: NOOP, removeWebhook: NOOP, enableWebhook: NOOP,
  listCheckpoints: NOOP, createCheckpoint: NOOP, diffCheckpoint: NOOP, restoreCheckpoint: NOOP,
} as never;

const DRIVER_ON: XlbScheduleDriver = { env: "XIAOLEI_SCHEDULER", started: true };
const DRIVER_OFF: XlbScheduleDriver = { env: "XIAOLEI_SCHEDULER", started: false };

const mkSchedule = (p: Partial<XlbSchedule> = {}): XlbSchedule => ({
  id: "abcdef12-0000",
  trigger: "cron",
  expr: "*/5 * * * *",
  task: "写报告",
  user_id: "default_user",
  session_id: "sess-1",
  enabled: true,
  max_runs: null,
  run_count: 2,
  created_at: "2026-11-26T00:00:00+00:00",
  next_run: "2026-11-26T00:05:00+00:00",
  done: false,
  ...p,
});

const mkWebhook = (p: Partial<XlbWebhook> = {}): XlbWebhook => ({
  id: "12345678-0000",
  secret: "",
  task: "收到推送后自检",
  user_id: "default_user",
  session_id: "sess-1",
  enabled: true,
  max_trigger: 5,
  trigger_count: 1,
  created_at: "2026-11-26T00:00:00+00:00",
  last_triggered: "2026-11-26T00:01:00+00:00",
  last_result: null,
  done: false,
  ...p,
});

describe("AutomationsView 渲染", () => {
  it("空态：无计划/无 webhook 时给引导文案", () => {
    const html = renderToStaticMarkup(
      createElement(AutomationsView, { schedules: [], webhooks: [], checkpoints: [], driver: DRIVER_OFF, loading: false, api: FAKE_API }),
    );
    expect(html).toContain("暂无定时计划");
    expect(html).toContain("新建计划");
    expect(html).toContain("自动化");
  });

  it("计划卡：id 前 8 + trigger/expr + 任务 + 下次触发", () => {
    const html = renderToStaticMarkup(
      createElement(AutomationsView, { schedules: [mkSchedule()], webhooks: [], checkpoints: [], driver: DRIVER_ON, loading: false, api: FAKE_API }),
    );
    expect(html).toContain("abcdef12");
    expect(html).toContain("*/5 * * * *");
    expect(html).toContain("写报告");
    expect(html).toContain("下次");
    expect(html).toContain("调度器运行中");
  });

  it("webhook tab 按钮带计数（静态首屏默认 schedule，tab 切换内容需交互）", () => {
    const html = renderToStaticMarkup(
      createElement(AutomationsView, { schedules: [], webhooks: [mkWebhook()], checkpoints: [], driver: DRIVER_OFF, loading: false, api: FAKE_API }),
    );
    expect(html).toContain("Webhook (1)");
    expect(html).toContain("定时计划 (0)");
    expect(html).toContain("快照回滚 (0)");
  });

  it("驱动停用时给出 env 开法提示", () => {
    const html = renderToStaticMarkup(
      createElement(AutomationsView, { schedules: [], webhooks: [], checkpoints: [], driver: DRIVER_OFF, loading: false, api: FAKE_API }),
    );
    expect(html).toContain("XIAOLEI_SCHEDULER=1");
  });
});

describe("XlbShell 接线（源文件字符串守卫）", () => {
  it('ViewId automation + <AutomationsView 渲染行 + listSchedules/listWebhooks 取数', () => {
    const src = readFileSync("src/xlb/XlbShell.tsx", "utf-8");
    expect(src).toContain('"goal" | "automation"');
    expect(src).toMatch(/<AutomationsView[^>]*schedules=/);
    expect(src).toContain("api.listSchedules()");
    expect(src).toContain("api.listWebhooks()");
    expect(src).toContain('loadView("automation")');
  });
});

describe("xlb-api 自动化方法齐全（类型面）", () => {
  it("createXlbApi 返回体含 schedule + webhook 全部方法", () => {
    const mod = readFileSync("src/xlb/xlb-api.ts", "utf-8");
    for (const m of [
      "listSchedules", "scheduleDriver", "addSchedule", "removeSchedule", "enableSchedule",
      "listWebhooks", "addWebhook", "removeWebhook", "enableWebhook",
      "listCheckpoints", "createCheckpoint", "diffCheckpoint", "restoreCheckpoint",
    ]) expect(mod).toContain(m);
    expect(mod).toContain("/api/schedule/schedules");
    expect(mod).toContain("/api/webhook");
    expect(mod).toContain("/api/checkpoints");
  });
});
