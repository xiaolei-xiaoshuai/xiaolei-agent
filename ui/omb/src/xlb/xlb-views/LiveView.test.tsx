import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { LiveView } from "./LiveView";

/**
 * LiveView 实时画面面板守卫（2026-11-26）：
 * 静态渲染锁（空态 / 文案 / 两 tab）+ XlbShell 接线 + xlb-api 方法与 WS hooks。
 * 交互（getDisplayMedia / 推帧 / 锁开关）走后端 live 路由回归测试，不在此重复。
 */
const FAKE_API = {
  liveStatus: () => Promise.resolve({ browser: { channel: "default", has_frame: false, frame_count: 0, last_ts: null, subscribers: 0 }, lock: { locked: false, reason: "", since: null } }),
  publishLiveFrame: () => Promise.resolve({ channel: "default", has_frame: true, frame_count: 1, last_ts: 1, subscribers: 0 }),
  getLiveLock: () => Promise.resolve({ locked: false, reason: "", since: null }),
  setLiveLock: () => Promise.resolve({ locked: true, reason: "test", since: 1 }),
} as never;

describe("LiveView 渲染", () => {
  it("Browser Live 默认 tab：空态 + 测试帧按钮 + 频道输入", () => {
    const html = renderToStaticMarkup(createElement(LiveView, { api: FAKE_API }));
    expect(html).toContain("实时画面");
    expect(html).toContain("Browser Live");
    expect(html).toContain("等待画面帧");
    expect(html).toContain("发送测试帧");
    expect(html).toContain("Screen Watch");
  });

  it("两 tab 按钮：Browser Live / Screen Watch 均在（锁控件在 Screen Watch tab 内，需交互切换）", () => {
    const html = renderToStaticMarkup(createElement(LiveView, { api: FAKE_API }));
    expect(html).toContain("Browser Live");
    expect(html).toContain("Screen Watch");
    expect((html.match(/aria-pressed=/g) || []).length).toBeGreaterThanOrEqual(2);
  });
});

describe("XlbShell 接线（源文件字符串守卫）", () => {
  it('ViewId live + <LiveView 渲染行', () => {
    const src = readFileSync("src/xlb/XlbShell.tsx", "utf-8");
    expect(src).toContain('"automation" | "live"');
    expect(src).toMatch(/<LiveView[^>]*api=/);
    expect(src).toContain('id: "live"');
  });
});

describe("xlb-api 实时画面方法与 hooks 齐全", () => {
  it("REST 方法 + 两个 WS hook 都在", () => {
    const mod = readFileSync("src/xlb/xlb-api.ts", "utf-8");
    for (const m of ["liveStatus", "publishLiveFrame", "getLiveLock", "setLiveLock", "useLiveFrameWs", "useLiveLockWs"]) {
      expect(mod).toContain(m);
    }
    expect(mod).toContain("/api/live/browser/ws");
    expect(mod).toContain("/api/live/lock/ws");
    expect(mod).toContain("/api/live/browser/frame");
  });
});
