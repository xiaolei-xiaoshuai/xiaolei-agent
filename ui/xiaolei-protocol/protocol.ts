/**
 * xiaolei-protocol — 小雷版 Agent UI 与后端之间的事件/会话契约。
 *
 * M0 完全对齐 `api/routes/session_adapter.py` 的既有事实（不发明新语义）：
 * - REST: /api/sessions, /api/sessions/{sid}, POST /chat, /stop, /regenerate, /patch, /approve
 * - SSE:  GET /api/sessions/{sid}/events → { type: "start" | "token" | "done" | "error" | "stream_end" }
 *
 * M1 起扩展 tool.step / agent.event / approval.request / provider.health
 * （数据源：conversation_ledger / mailbox / provider_health，见设计稿 §4）。
 * 扩展规则：只追加 union 成员，不改既有成员形状。
 */

export type XlbRole = "user" | "assistant" | "system";

export interface XlbMessage {
  role: XlbRole;
  content: string;
  /** unix 秒（2026-10-26 批 A: 聊天列日期分隔/时间戳数据源; 旧快照/回放行缺席时前端降级不显） */
  ts?: number;
}

export type XlbSessionStatus = "idle" | "running";

export interface XlbSession {
  id: string;
  messages: XlbMessage[];
  model: string;
  auto_approve: boolean;
  status: XlbSessionStatus;
  /** unix 秒 */
  created: number;
  /** 2026-11-25 UI 隐藏旗（隐藏≠删除, 后端数据保留; 缺省=可见, 老快照无此键前端按 false） */
  hidden?: boolean;
  /** B1 归属 bot（""=小雷桶; 归档 bot 的会话由 sessionBotMap 回落） */
  bot?: string;
}

// ── SSE 事件（session_adapter.sse_generator 推送的 JSON 行）──────────────
export type XlbSseEvent =
  | { type: "start"; message: string }
  | { type: "token"; text: string }
  | { type: "done"; answer: string; success: boolean }
  | { type: "error"; message: string }
  | { type: "stream_end" };

export type XlbSseEventType = XlbSseEvent["type"];

/** M1 预留（后端尚未推送，前端解析到未知 type 时忽略而非报错） */
export type XlbSseEventFuture =
  | { type: "tool"; tool: string; args_digest: string; ok: boolean; spill_path?: string }
  | { type: "agent"; task_id: string; phase: string; mailbox_digest: string }
  | { type: "approval"; id: string; tool: string; args_digest: string; risk_digest: string }
  | { type: "provider.health"; provider: string; success_3min: number; rpm_eff: number; inflight: number; queue_depth: number };

/** 判定一条 SSE data 行是不是已知事件；未知 type 原样返回（forward-compatible） */
export function parseXlbEvent(raw: string): XlbSseEvent | XlbSseEventFuture | null {
  let ev: { type?: unknown };
  try {
    ev = JSON.parse(raw);
  } catch {
    return null;
  }
  if (ev && typeof ev === "object" && typeof ev.type === "string") {
    return ev as unknown as XlbSseEvent;
  }
  return null;
}

// ── REST 响应形状 ─────────────────────────────────────────────────────────
export interface XlbSessionCreateReq {
  model?: string;
  auto_approve?: boolean;
}

export interface XlbSessionPatchReq {
  model?: string;
  auto_approve?: boolean;
  bot?: string; // B1 2026-10-30: 归属 bot（""=小雷桶; undefined=不改动）
  hidden?: boolean; // 2026-11-25: 隐藏/恢复; undefined=不改动（隐藏≠删除, GET 仍返回该会话）
}

/** POST /api/sessions/{sid}/chat */
export interface XlbChatReq {
  message: string;
  slash?: boolean;
}

/** POST /api/sessions/{sid}/approve（M0 后端为占位实现，返回 approved=true） */
export interface XlbApproveReq {
  tool_call_id: string;
  decision?: "allow" | "deny";
}

/** 客户端 → 后端操作总表（供 Electron preload / M1 聚合路由复用同一套词表） */
export type XlbClientOp =
  | { op: "session.list" }
  | { op: "session.create"; req: XlbSessionCreateReq }
  | { op: "chat.send"; sid: string; req: XlbChatReq }
  | { op: "session.stop"; sid: string }
  | { op: "session.regenerate"; sid: string }
  | { op: "session.patch"; sid: string; req: XlbSessionPatchReq }
  | { op: "approval.decide"; sid: string; req: XlbApproveReq };

// ── 通用：SSE 解析（fetch 流式客户端复用）────────────────────────────────
/** 按 \n\n 分帧，取 `data:` 行的 payload；keepalive（`: keepalive`）跳过 */
export function sseDataLines(chunk: string): string[] {
  const out: string[] = [];
  for (const frame of chunk.split("\n\n")) {
    const data = frame
      .split("\n")
      .filter((l) => l.startsWith("data:"))
      .map((l) => l.slice(5).trimStart())
      .join("");
    if (data) out.push(data);
  }
  return out;
}
