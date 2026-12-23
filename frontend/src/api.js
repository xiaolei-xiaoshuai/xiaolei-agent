// api.js — 后端 REST + SSE 客户端
const BASE = "/api";

async function j(method, path, body) {
  const r = await fetch(BASE + path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}

export const api = {
  health: () => j("GET", "/health"),
  commands: () => j("GET", "/commands"),
  listSessions: () => j("GET", "/sessions"),
  createSession: (p) => j("POST", "/sessions", p || {}),
  getSession: (id) => j("GET", `/sessions/${id}`),
  fork: (id, p) => j("POST", `/sessions/${id}/fork`, p || {}),
  deleteSession: (id) => j("DELETE", `/sessions/${id}`),
  patchSession: (id, p) => j("POST", `/sessions/${id}/patch`, p || {}),
  chat: (id, message, slash) => j("POST", `/sessions/${id}/chat`, { message, slash: !!slash }),
  stop: (id) => j("POST", `/sessions/${id}/stop`),
  regenerate: (id) => j("POST", `/sessions/${id}/regenerate`),
  approve: (id, tool_call_id, decision) =>
    j("POST", `/sessions/${id}/approve`, { tool_call_id, decision }),
};

// SSE 订阅会话事件流; 返回一个关闭函数。
// onEvent(ev) 每来一条事件调一次; onDone 可选(收到 stream_end 后)。
export function openEventStream(sessionId, onEvent, onDone) {
  const url = `${BASE}/sessions/${sessionId}/events`;
  const ctrl = new AbortController();
  (async () => {
    try {
      const r = await fetch(url, { signal: ctrl.signal });
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        // 按 SSE 帧解析: 事件之间用空行 \n\n 分隔
        let idx;
        while ((idx = buf.indexOf("\n\n")) >= 0) {
          const frame = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          for (const line of frame.split("\n")) {
            if (line.startsWith("data: ")) {
              try {
                const ev = JSON.parse(line.slice(6));
                onEvent(ev);
                if (ev.type === "stream_end" && onDone) onDone();
              } catch (_) {
                /* 忽略非 JSON 行 (如 keepalive) */
              }
            }
          }
        }
      }
    } catch (e) {
      if (e.name !== "AbortError") onEvent({ type: "error", message: `SSE 断开: ${e.message}` });
    }
  })();
  return () => ctrl.abort();
}
