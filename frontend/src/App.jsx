import React, { useCallback, useEffect, useRef, useState } from "react";
import { api, openEventStream } from "./api";
import SessionList from "./components/SessionList.jsx";
import ChatPanel from "./components/ChatPanel.jsx";

let idc = 0;
const nid = () => `b${Date.now().toString(36)}_${idc++}`;

export default function App() {
  const [sessions, setSessions] = useState([]);
  const [currentId, setCurrentId] = useState(null);
  const [blocks, setBlocks] = useState([]);
  const [running, setRunning] = useState(false);
  const [busy, setBusy] = useState(false);
  const sseRef = useRef(null);

  const closeStream = useCallback(() => {
    if (sseRef.current) {
      sseRef.current();
      sseRef.current = null;
    }
  }, []);
  useEffect(() => closeStream, [closeStream]); // 卸载清理

  const refreshSessions = useCallback(async () => {
    const rows = (await api.listSessions().catch(() => [])) || [];
    setSessions(rows);
    return rows;
  }, []);

  // 首个会话
  useEffect(() => {
    (async () => {
      const rows = await refreshSessions();
      if (rows.length === 0) {
        const s = await api.createSession({ model: "agnes", auto_approve: false });
        setSessions([s]);
        setCurrentId(s.id);
      } else {
        setCurrentId(rows[0].id);
      }
    })();
  }, [refreshSessions]);

  // 切会话 → 关旧流, 拉历史转 blocks
  const openSession = useCallback(
    async (id) => {
      if (id === currentId) return;
      closeStream();
      setCurrentId(id);
      setBlocks([]);
      setRunning(false);
      try {
        const s = await api.getSession(id);
        const bl = [];
        for (const m of s.messages || []) {
          if (m.role === "stream_end") continue;
          if (m.role === "user") bl.push({ id: nid(), role: "user", content: m.content });
          else if (m.role === "assistant")
            bl.push({ id: nid(), role: "assistant", content: m.content || "", streaming: false });
          else if (m.role === "tool")
            bl.push({
              id: nid(),
              role: "tool",
              toolId: m.tool_call_id,
              toolName: m.name || "(结果)",
              toolOutput: m.content || "",
              streaming: false,
            });
          else if (m.role === "system_notice") bl.push({ id: nid(), role: "notice", content: m.content });
        }
        setBlocks(bl);
      } catch (e) {
        setBlocks([{ id: nid(), role: "notice", content: `加载失败: ${e.message}`, error: true }]);
      }
      refreshSessions();
    },
    [currentId, closeStream, refreshSessions]
  );

  const newSession = useCallback(
    async (p = {}) => {
      closeStream();
      const s = await api.createSession({ model: "agnes", auto_approve: !!p.autoApprove });
      setSessions((prev) => [s, ...prev]);
      setCurrentId(s.id);
      setBlocks([]);
      setRunning(false);
    },
    [closeStream]
  );

  const deleteSession = useCallback(
    async (id) => {
      await api.deleteSession(id);
      const rows = await refreshSessions();
      if (id === currentId) {
        if (rows.length) openSession(rows[0].id);
        else newSession();
      }
    },
    [currentId, refreshSessions, openSession, newSession]
  );

  // SSE 事件 → blocks (reducer)
  const handleEvent = useCallback((ev) => {
    setBlocks((prev) => {
      const next = prev.slice();
      const t = ev.type;

      if (t === "round") {
        next.push({ id: nid(), role: "round_marker", content: `第 ${ev.n} 轮` });
      } else if (t === "token") {
        let ai = -1;
        for (let i = next.length - 1; i >= 0; i--)
          if (next[i].role === "assistant" && next[i].streaming) {
            ai = i;
            break;
          }
        if (ai >= 0) next[ai] = { ...next[ai], content: (next[ai].content || "") + ev.text };
        else next.push({ id: nid(), role: "assistant", content: ev.text || "", streaming: true });
      } else if (t === "tool_call") {
        next.push({
          id: nid(),
          role: "tool",
          toolId: ev.id,
          toolName: ev.name,
          toolArgs: ev.args,
          pending: true,
        });
      } else if (t === "tool_result") {
        const i = next.findIndex((b) => b.role === "tool" && b.toolId === ev.id);
        if (i >= 0)
          next[i] = {
            ...next[i],
            pending: false,
            toolOutput: ev.output,
            denied: !!ev.denied,
            toolName: ev.name || next[i].toolName,
          };
        else
          next.push({
            id: nid(),
            role: "tool",
            toolId: ev.id,
            toolName: ev.name,
            toolOutput: ev.output,
            denied: !!ev.denied,
          });
      } else if (t === "approval_request") {
        const i = next.findIndex((b) => b.role === "tool" && b.toolId === ev.id);
        if (i >= 0) next[i] = { ...next[i], needsApproval: true };
      } else if (t === "approval_decision") {
        const i = next.findIndex((b) => b.role === "tool" && b.toolId === ev.id);
        if (i >= 0) next[i] = { ...next[i], approvalDecision: ev.decision, needsApproval: false };
      } else if (t === "slash_notice") {
        next.push({ id: nid(), role: "notice", content: ev.content });
      } else if (t === "done") {
        const hasAssistant = next.some((b) => b.role === "assistant" && (b.content || "").trim());
        if (ev.answer && !hasAssistant) next.push({ id: nid(), role: "assistant", content: ev.answer });
        next.forEach((b) => {
          if (b.role === "assistant") b.streaming = false;
        });
      } else if (t === "error") {
        next.push({ id: nid(), role: "notice", content: `⚠️ ${ev.message}`, error: true });
      } else if (t === "stream_end") {
        next.forEach((b) => {
          if (b.role === "assistant") b.streaming = false;
        });
        setRunning(false);
      }
      return next;
    });
  }, []);

  const submit = useCallback(
    async (text, opts = {}) => {
      if (!currentId || running || busy) return;
      setBusy(true);
      try {
        const isSlash = opts.slash ? true : text.trim().startsWith("/");
        setBlocks((p) => [...p, { id: nid(), role: "user", content: text }]);
        setRunning(true);
        closeStream();
        sseRef.current = openEventStream(currentId, handleEvent);
        await api.chat(currentId, text, isSlash);
      } catch (e) {
        setBlocks((p) => [...p, { id: nid(), role: "notice", content: `发送失败: ${e.message}`, error: true }]);
        setRunning(false);
      } finally {
        setBusy(false);
      }
    },
    [currentId, running, busy, handleEvent, closeStream]
  );

  const approve = useCallback(
    async (toolId, decision) => {
      if (!currentId) return;
      try {
        await api.approve(currentId, toolId, decision);
      } catch (e) {
        setBlocks((p) => [...p, { id: nid(), role: "notice", content: `审批失败: ${e.message}`, error: true }]);
      }
    },
    [currentId]
  );

  // 当前会话 meta (模型 / 自动审批), 驱动状态栏
  const [meta, setMeta] = useState({ model: "", autoApprove: false });
  const setMetaFor = (id) => {
    api.getSession(id).then((s) => setMeta({ model: s.model, autoApprove: s.auto_approve })).catch(() => {});
  };
  useEffect(() => {
    if (currentId) setMetaFor(currentId);
  }, [currentId]); // eslint-disable-line react-hooks/exhaustive-deps

  const onStop = useCallback(async () => {
    if (!currentId || !running) return;
    try {
      await api.stop(currentId);
      setBlocks((p) => [...p, { id: nid(), role: "notice", content: "⏹ 已请求停止 (当前轮结束后中止)" }]);
    } catch {
      /* 后端可能已结束 */
    }
  }, [currentId, running]);

  const onRegenerate = useCallback(async () => {
    if (!currentId || running) return;
    // 截断到最后一个 user 块, 丢弃要重生成的旧助手回复
    setBlocks((p) => {
      let lastUser = -1;
      for (let i = p.length - 1; i >= 0; i--) if (p[i].role === "user") { lastUser = i; break; }
      return lastUser >= 0 ? p.slice(0, lastUser + 1) : p;
    });
    setRunning(true);
    if (!sseRef.current) sseRef.current = openEventStream(currentId, handleEvent);
    try {
      await api.regenerate(currentId);
    } catch (e) {
      setRunning(false);
      setBlocks((p) => [...p, { id: nid(), role: "notice", content: `重新生成失败: ${e.message}`, error: true }]);
    }
  }, [currentId, running, handleEvent]);

  const onToggleAutoApprove = useCallback(
    async (val) => {
      if (!currentId) return;
      setMeta((m) => ({ ...m, autoApprove: val }));
      try {
        await api.patchSession(currentId, { auto_approve: val });
      } catch {
        /* 忽略 */
      }
    },
    [currentId]
  );

  // 把 meta 同步进 sessionMeta (含 status), 喂给 ChatPanel 状态栏
  const sessionMeta = { model: meta.model || "agnes", autoApprove: meta.autoApprove, status: running ? "running" : "idle" };

  return (
    <div className="flex h-full">
      <SessionList
        sessions={sessions}
        currentId={currentId}
        onPick={openSession}
        onNew={() => newSession({})}
        onNewAuto={() => newSession({ autoApprove: true })}
        onDelete={deleteSession}
      />
      <ChatPanel
        blocks={blocks}
        running={running}
        busy={busy}
        onSend={submit}
        onApprove={approve}
        onStop={onStop}
        onRegenerate={onRegenerate}
        onToggleAutoApprove={onToggleAutoApprove}
        sessionMeta={sessionMeta}
      />
    </div>
  );
}
