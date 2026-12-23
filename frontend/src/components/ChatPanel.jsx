// ChatPanel.jsx — 主聊天区: 顶部状态栏 + 流式 blocks + 工具卡(审批/复制) + 停止/重生成
import React, { useEffect, useRef, useState } from "react";
import CommandInput from "./CommandInput.jsx";
import Markdown from "./Markdown.jsx";

function ToolCard({ b, onApprove }) {
  const [expanded, setExpanded] = useState(true);
  const [copied, setCopied] = useState(false);
  const isDenied = b.denied;
  const copy = async () => {
    if (!b.toolOutput) return;
    try {
      await navigator.clipboard.writeText(b.toolOutput);
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    } catch (_) {}
  };
  const icon =
    b.toolName === "write_file" ? "✎" : b.toolName === "run_shell" ? "⌁" : b.toolName === "read_file" ? "📄" : "📁";
  return (
    <div
      className={`my-2 rounded-xl border ${
        isDenied ? "border-rose-900/60 bg-rose-950/30" : "border-[#262c40] bg-[#12151f]"
      } overflow-hidden`}
    >
      <div className="flex items-center gap-2 px-3 py-2 text-[12px]">
        <span className="text-base leading-none">{icon}</span>
        <span className="text-[#8ea2ff] font-mono">{b.toolName}</span>
        {b.needsApproval && (
          <span className="rounded bg-amber-900/40 px-1.5 py-0.5 text-[10px] text-amber-300">需要审批</span>
        )}
        {b.pending && !b.needsApproval && (
          <span className="text-slate-500 animate-pulse">执行中…</span>
        )}
        {b.approvalDecision && (
          <span
            className={`text-[11px] ${
              b.approvalDecision === "deny" ? "text-rose-400" : b.approvalDecision === "auto" ? "text-slate-500" : "text-emerald-400"
            }`}
          >
            {b.approvalDecision === "deny" ? "已拒绝" : b.approvalDecision === "auto" ? "自动批准" : "已批准"}
          </span>
        )}
        {b.toolOutput && !b.pending && (
          <button onClick={copy} className="ml-auto text-[11px] text-slate-500 hover:text-slate-200">
            {copied ? "✓ 已复制" : "复制结果"}
          </button>
        )}
      </div>

      {b.needsApproval && (
        <div className="flex items-center gap-2 px-3 pb-2">
          <button
            onClick={() => onApprove(b.toolId, "allow")}
            className="rounded-lg bg-emerald-600 px-3 py-1 text-[12px] font-medium text-white hover:bg-emerald-500"
          >
            ✓ 批准执行
          </button>
          <button
            onClick={() => onApprove(b.toolId, "deny")}
            className="rounded-lg bg-[#2a2f42] px-3 py-1 text-[12px] text-slate-300 hover:bg-[#3a4058]"
          >
            ✕ 拒绝
          </button>
          <button onClick={() => setExpanded((v) => !v)} className="ml-auto text-[11px] text-slate-500 hover:text-slate-300">
            {expanded ? "收起参数" : "查看参数"}
          </button>
        </div>
      )}

      {expanded && b.toolArgs && (
        <pre className="mx-3 mb-2 rounded-lg bg-black/30 px-3 py-2 text-[11px] text-slate-400 overflow-x-auto">
          {JSON.stringify(b.toolArgs, null, 2)}
        </pre>
      )}

      {b.toolOutput && !b.pending && (
        <pre
          className={`mx-3 mb-3 rounded-lg px-3 py-2 text-[12px] overflow-x-auto max-h-72 overflow-y-auto font-mono ${
            isDenied ? "bg-rose-950/40 text-rose-300" : "bg-[#0b0e14] text-slate-300"
          }`}
        >
          {b.toolOutput}
        </pre>
      )}
    </div>
  );
}

function AssistantBlock({ b, onRegenerate, isLast, running }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    if (!b.content) return;
    try {
      await navigator.clipboard.writeText(b.content);
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    } catch (_) {}
  };
  const empty = !b.content?.trim();
  return (
    <div className="mt-3">
      <div
        className={`max-w-[85%] rounded-2xl rounded-bl-sm bg-[#1a1f31] px-4 py-2.5 text-[14px] text-slate-100 ${
          b.streaming ? "cursor-blink" : ""
        }`}
      >
        {empty ? <span className="text-slate-500 text-[13px]">（正在生成…）</span> : <Markdown text={b.content} />}
      </div>
      {!b.streaming && !empty && isLast && (
        <div className="mt-1 flex items-center gap-3 pl-1 text-[11px] text-slate-500">
          <button onClick={copy} className="hover:text-slate-200 transition-colors">
            {copied ? "✓ 已复制" : "⧉ 复制"}
          </button>
          <button onClick={onRegenerate} disabled={running} className="hover:text-slate-200 transition-colors disabled:opacity-40">
            ↻ 重新生成
          </button>
        </div>
      )}
    </div>
  );
}

function Block({ b, onApprove, onRegenerate, isLast, running }) {
  switch (b.role) {
    case "user":
      return (
        <div className="mt-3 flex justify-end">
          <div className="max-w-[75%] rounded-2xl rounded-br-sm bg-[#3a40a0] px-4 py-2.5 text-[14px] text-white whitespace-pre-wrap">
            {b.content}
          </div>
        </div>
      );
    case "assistant":
      return <AssistantBlock b={b} onRegenerate={onRegenerate} isLast={isLast} running={running} />;
    case "tool":
      return b.needsApproval || b.toolOutput || b.pending ? <ToolCard b={b} onApprove={onApprove} /> : null;
    case "round_marker":
      return (
        <div className="mt-3 flex items-center gap-2 text-[11px] text-slate-500">
          <span className="h-px flex-1 bg-[#232842]" /> {b.content} <span className="h-px flex-1 bg-[#232842]" />
        </div>
      );
    case "notice":
      return (
        <div
          className={`mt-2 rounded-lg px-3 py-2 text-[12px] whitespace-pre-wrap ${
            b.error ? "bg-rose-950/40 text-rose-300" : "bg-[#161b29] text-slate-400"
          }`}
        >
          {b.content}
        </div>
      );
    default:
      return null;
  }
}

export default function ChatPanel({
  blocks,
  running,
  busy,
  onSend,
  onApprove,
  onStop,
  onRegenerate,
  sessionMeta,
  onToggleAutoApprove,
}) {
  const scrollRef = useRef(null);
  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [blocks]);

  const lastAssistant = blocks.filter((b) => b.role === "assistant").slice(-1)[0]?.id;
  const st = sessionMeta?.status || "idle";

  return (
    <main className="flex-1 flex flex-col min-w-0">
      {/* 顶部状态栏 */}
      <div className="flex items-center gap-3 border-b border-[#1c2130] bg-[#0e1119] px-5 py-2.5">
        <span
          className={`inline-block h-2.5 w-2.5 rounded-full ${
            st === "running" ? "bg-[#8ea2ff] animate-pulse" : st === "compacting" ? "bg-amber-400 animate-pulse" : "bg-emerald-500"
          }`}
        />
        <span className="text-[13px] font-medium text-slate-200">
          {st === "running" ? "运行中" : st === "compacting" ? "压缩中" : "就绪"}
        </span>
        <span className="rounded-full bg-[#1a1f31] px-2 py-0.5 text-[11px] text-slate-400 font-mono">
          {sessionMeta?.model || "agnes"}
        </span>

        <div className="ml-auto flex items-center gap-2">
          <label className="flex items-center gap-1.5 text-[11px] text-slate-400 cursor-pointer select-none">
            <input
              type="checkbox"
              checked={!!sessionMeta?.autoApprove}
              onChange={(e) => onToggleAutoApprove?.(e.target.checked)}
              className="accent-amber-500"
            />
            自动审批
          </label>
          {running ? (
            <button
              onClick={onStop}
              className="rounded-lg bg-rose-600 px-3 py-1 text-[12px] font-medium text-white hover:bg-rose-500"
            >
              ■ 停止
            </button>
          ) : (
            <button
              onClick={onRegenerate}
              disabled={busy || !lastAssistant}
              className="rounded-lg bg-[#1a1f31] px-3 py-1 text-[12px] text-slate-300 hover:bg-[#20263c] disabled:opacity-40"
            >
              ↻ 重新生成
            </button>
          )}
        </div>
      </div>

      {/* 消息流 */}
      <div ref={scrollRef} className="flex-1 overflow-y-auto px-6 py-4">
        <div className="mx-auto max-w-3xl">
          {blocks.length === 0 && !running && (
            <div className="pt-24 text-center text-slate-600 text-[14px] leading-relaxed">
              开始和小雷对话吧。
              <br />
              输入 <code className="text-slate-400">/</code> 调出命令面板，让它读文件、列目录、跑命令。
            </div>
          )}
          {blocks.map((b) => (
            <Block key={b.id} b={b} onApprove={onApprove} onRegenerate={onRegenerate} isLast={b.id === lastAssistant} running={running} />
          ))}
          {running && (
            <div className="mt-3 flex items-center gap-2 text-[12px] text-slate-500">
              <span className="inline-block h-2 w-2 rounded-full bg-[#8ea2ff] animate-pulse" />
              小雷正在思考 / 执行… <span className="text-slate-600">（点上方「停止」可中止）</span>
            </div>
          )}
        </div>
      </div>

      {/* 输入区 */}
      <div className="border-t border-[#1c2130] bg-[#0e1119] px-6 py-3">
        <div className="mx-auto max-w-3xl">
          <CommandInput onSend={onSend} running={running} busy={busy} />
        </div>
      </div>
    </main>
  );
}
