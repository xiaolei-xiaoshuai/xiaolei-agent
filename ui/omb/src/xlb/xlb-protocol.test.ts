import { describe, expect, it } from "vitest";
import { parseXlbEvent, sseDataLines } from "../../../xiaolei-protocol/protocol";

describe("xiaolei-protocol", () => {
  describe("parseXlbEvent", () => {
    it("parses known SSE event shapes", () => {
      expect(parseXlbEvent(JSON.stringify({ type: "token", text: "hi" }))).toEqual({ type: "token", text: "hi" });
      expect(parseXlbEvent(JSON.stringify({ type: "done", answer: "x", success: true }))).toEqual({
        type: "done",
        answer: "x",
        success: true,
      });
    });

    it("keeps unknown (future) types instead of rejecting", () => {
      const ev = parseXlbEvent(JSON.stringify({ type: "tool", tool: "read_file", args_digest: "sha1:…", ok: true }));
      expect(ev).toMatchObject({ type: "tool" });
    });

    it("returns null on non-JSON or shapeless payloads", () => {
      expect(parseXlbEvent("not json")).toBeNull();
      expect(parseXlbEvent(JSON.stringify({ type: 42 }))).toBeNull();
      expect(parseXlbEvent(JSON.stringify({}))).toBeNull();
    });
  });

  describe("sseDataLines", () => {
    it("extracts data payloads, skips keepalive comments", () => {
      const chunk = `data: {"type":"start","message":"m"}\n\n: keepalive\ndata: {"type":"token","text":"a"}\n\n`;
      expect(sseDataLines(chunk)).toEqual([
        '{"type":"start","message":"m"}',
        '{"type":"token","text":"a"}',
      ]);
    });

    it("joins multi-line data fields within one frame", () => {
      const chunk = 'data: {"type":\ndata: "token"}\n\n';
      expect(sseDataLines(chunk)).toEqual(['{"type":"token"}']);
    });

    it("returns [] for empty chunks", () => {
      expect(sseDataLines("")).toEqual([]);
      expect(sseDataLines(": keepalive\n\n")).toEqual([]);
    });
  });
});
