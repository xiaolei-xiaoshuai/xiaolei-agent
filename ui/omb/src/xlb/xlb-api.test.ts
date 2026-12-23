import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { createXlbApi, xlbApiBase } from "./xlb-api";
import type { XlbEventSink } from "./xlb-api";

/**
 * subscribeEvents 契约（industrial 关键）：
 * - 后端 sse_generator 不重放，断线期间 Queue 事件永久丢失 → 客户端靠 onReconnect 对账
 * - onReconnect 必须只在「首次连接之后」的每次 open 触发，不能误报首连
 */
type MockES = { url: string; onmessage: ((m: { data: string }) => void) | null; onopen: (() => void) | null; closed: boolean; close: () => void };
let mockES: MockES | null = null;
let MockESClass: unknown = null;

beforeEach(() => {
  MockESClass = class {
    url: string;
    onmessage: MockES["onmessage"] = null;
    onopen: MockES["onopen"] = null;
    closed = false;
    constructor(url: string) {
      this.url = url;
      mockES = this;
    }
    close() {
      this.closed = true;
    }
  };
  mockES = null;
  vi.stubGlobal("EventSource", MockESClass);
});

afterEach(() => {
  vi.unstubAllGlobals();
  mockES = null;
});

describe("subscribeEvents", () => {
  it("delivers parsed events via onmessage sink, skips non-JSON frames", () => {
    const api = createXlbApi();
    const seen: unknown[] = [];
    const sink: XlbEventSink = (ev) => {
      seen.push(ev);
    };
    api.subscribeEvents("abc123", sink);
    const es = mockES!;
    expect(es.url.endsWith("/api/sessions/abc123/events")).toBe(true);
    es.onmessage?.({ data: `data: ${JSON.stringify({ type: "token", text: "hi" })}` }); // 模拟整帧（含 data: 前缀）→ 非纯 JSON，跳过
    es.onmessage?.({ data: JSON.stringify({ type: "token", text: "hi" }) }); // EventSource 实际给出的是 data 字段内容
    expect(seen).toEqual([{ type: "token", text: "hi" }]);
    es.onmessage?.({ data: ": keepalive" });
    expect(seen).toHaveLength(1);
  });

  it("fires onReconnect only after the first successful open, once per reopen", () => {
    const api = createXlbApi();
    let reconnects = 0;
    api.subscribeEvents("s1", () => {}, { onReconnect: () => { reconnects += 1; } });
    const es = mockES!;
    es.onopen?.(); // 首次连接 → 不算重连
    expect(reconnects).toBe(0);
    es.onopen?.(); // 断流重连 #1
    es.onopen?.(); // 断流重连 #2
    expect(reconnects).toBe(2);
  });

  it("close() detaches the stream", () => {
    const api = createXlbApi();
    const unsub = api.subscribeEvents("s1", () => {});
    const es = mockES!;
    unsub();
    expect(es.closed).toBe(true);
  });

  it("base resolution: window > localStorage > same-origin", () => {
    // same-origin（默认，测试环境无 localStorage 值）
    expect(xlbApiBase()).toBe("");
  });
});

/** 2026-11-25: 会话隐藏旗——hideSession/showSession 薄包装走同一 patch 端点（body 只带 hidden）,
 *  listSessions 契约不变（拉全量不本地过滤, 非 UI 消费者照查） */
describe("hideSession / showSession（patch {hidden} 薄包装）", () => {
  it("hideSession 发 POST /sessions/{sid}/patch body {hidden:true}; showSession 反向", async () => {
    const api = createXlbApi();
    const calls: Array<{ url: string; init: RequestInit }> = [];
    const origFetch = globalThis.fetch;
    const fakeFetch = (async (input: unknown, init?: RequestInit) => {
      calls.push({ url: String(input), init: init ?? {} });
      return new Response(JSON.stringify({ id: "abc", hidden: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch;
    vi.stubGlobal("fetch", fakeFetch);
    try {
      await api.hideSession("abc");
      await api.showSession("abc");
      expect(calls).toHaveLength(2);
      expect(calls[0].url).toBe("/api/sessions/abc/patch");
      expect(JSON.parse(String(calls[0].init.body))).toEqual({ hidden: true });
      expect(calls[1].url).toBe("/api/sessions/abc/patch");
      expect(JSON.parse(String(calls[1].init.body))).toEqual({ hidden: false });
      expect(String(calls[0].init.method)).toBe("POST");
    } finally {
      vi.unstubAllGlobals();
      vi.stubGlobal("fetch", origFetch);
    }
  });

  it("listSessions 仍拉全量不本地过滤（隐藏会话照返, 过滤只在前端壳）", async () => {
    const api = createXlbApi();
    const origFetch = globalThis.fetch;
    const fakeFetch = (async () =>
      new Response(
        JSON.stringify([
          { id: "a", hidden: false },
          { id: "b", hidden: true },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } },
      )) as typeof fetch;
    vi.stubGlobal("fetch", fakeFetch);
    try {
      const rows = await api.listSessions();
      expect(rows.map((r) => r.id)).toEqual(["a", "b"]);
    } finally {
      vi.unstubAllGlobals();
      vi.stubGlobal("fetch", origFetch);
    }
  });
});
