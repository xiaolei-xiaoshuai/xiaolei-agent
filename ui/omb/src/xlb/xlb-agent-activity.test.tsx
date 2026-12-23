import { createElement, act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgentActivity } from "./AgentActivity";
import type { XlbAgentRow } from "./xlb-api";

/**
 * AgentActivity (M1.7 活动抽屉) 渲染守卫：
 * 每行 = task_id 缩写 + phase + 信箱深度 + digest（单行, title 全文）；空态文案。
 * 2026-10-26 增：模块级 FIRST_SEEN「在飞 Ns」秒表（动态渲染 + fake timers）。
 */
const rows: XlbAgentRow[] = [
  { task_id: "abcdef1234567890", phase: "writing", mailbox_digest: "报告已写完一半", mailbox_depth: 3, task: "分析 X", profile: "researcher" },
  { task_id: "second-agent-0001", phase: "exploring", mailbox_digest: "" },
];

let root: Root | undefined;
let container: HTMLElement | undefined;

afterEach(() => {
  if (root) act(() => root!.unmount());
  root = undefined;
  container?.remove();
  container = undefined;
  vi.useRealTimers();
});

describe("AgentActivity", () => {
  it("每行渲染 task_id 缩写 + phase + 信箱 + digest", () => {
    const html = renderToStaticMarkup(createElement(AgentActivity, { agents: rows, loading: false }));
    expect(html).toContain("abcdef1234"); // slice(0, 12)
    expect(html).toContain("writing");
    expect(html).toContain("exploring");
    expect(html).toContain("信箱 3");
    expect(html).toContain("报告已写完一半");
    expect(html).toContain("2 在飞");
  });

  it("空 digest 回退 task 文案", () => {
    const html = renderToStaticMarkup(createElement(AgentActivity, { agents: [rows[1]], loading: false }));
    expect(html).toContain("（暂无信箱消息）");
  });

  it("空列表 → 空态文案；loading → 加载中", () => {
    expect(renderToStaticMarkup(createElement(AgentActivity, { agents: [], loading: false })))
      .toContain("无在飞子代理");
    expect(renderToStaticMarkup(createElement(AgentActivity, { agents: [], loading: true })))
      .toContain("加载中");
  });

  // 模块级 FIRST_SEEN 防串扰: unique task_id
  it("在飞秒表：first_seen 记录后出「在飞 Ns」, 1s tick 刷新（fake timers 推进 2s → 在飞 2.0s）", () => {
    vi.useFakeTimers();
    const agent: XlbAgentRow = { task_id: "zz-elapsed-guard-001", phase: "writing", task: "计时守卫", mailbox_digest: "" };
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    act(() => {
      root!.render(createElement(AgentActivity, { agents: [agent], loading: false }));
    });
    expect(container.querySelector("[data-testid=agent-elapsed]")?.textContent).toContain("在飞 0ms");
    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    expect(container.querySelector("[data-testid=agent-elapsed]")?.textContent).toContain("在飞 2.0s");
  });
});
