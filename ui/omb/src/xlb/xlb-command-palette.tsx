/**
 * XlbCommandPalette — 全量 CLI 命令目录面板（玻璃模态）。
 *
 * 视觉骨架取自 components/CommandPalette.tsx @2026-10-26 快照（玻璃 bg-card 模态 /
 * border-hairline / rounded-xl / shadow-2xl shadow-black/60；分组 uppercase 头
 * text-[11px] font-medium uppercase tracking-[0.08em] text-ink-secondary；选中行
 * bg-raised + hover:bg-raised/50；kbd esc chip；⌘K 开/关），数据源换 xlb 命令目录：
 * api.listCommandCatalog() → GET /api/extensions/ui-commands-catalog（单源 =
 * cli.command_panel 分组 + COMMAND_HELP, 与 CLI 自动同步, executable 标注）。
 *
 * 行语义（用户拍板 2026-10-26: 全量列出 + 可执行性标注; 批 C 升级 2026-10-26）：
 * - executable 行（headless 可执行）→ Enter/点选在壳里跑 api.sendChat(sid, "/name", true)
 *   （复用现有 slash 分派, 不进 LLM）后关面板；
 * - ⚡ engine 行（LLM 任务: run/task/smart/recall…）→ Enter/点选经 onPrefill 把 "/name "
 *   填进聊天输入框（带示例提示由行内 example 文本给）+ 关面板, 用户敲任务文本再发送
 *   （避免空参数直接发射引擎; 无活动会话或壳未接 onPrefill 时退回发送 "/name" 让后端
 *   回用法提示）；
 * - REPL-only 行 → "→ CLI 端" 徽标 + Copy 按钮（navigator.clipboard, 失败 textarea 兜底）,
 *   行内提示「已复制, 去 CLI 终端粘贴执行」; 面板保持开启（提示要留场上）。
 */
import { useEffect, useRef, useState } from "react";
import { Check, Copy, Search, Slash, Terminal, Zap } from "lucide-react";
import { cn } from "@/lib/cn";
import type { XlbCommandCatalog, XlbSessionApi } from "./xlb-api";

type Cmd = { name: string; desc: string; executable: boolean; example?: string; engine?: boolean };

/** clipboard 写入: 优先 navigator.clipboard, 降级 textarea select+execCommand（happy-dom/老浏览器不炸） */
async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    /* fall through */
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export interface XlbCommandPaletteProps {
  api: XlbSessionApi;
  /** 活动会话（有则 executable 行在壳里跑；无则全部走复制提示） */
  activeSid: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /**
   * 2026-10-26 批 C: ⚡ engine 行（LLM 任务）的落地方式 —— 把 "/name " 预填进壳的
   * 聊天输入框（用户补任务文本再发送, 避免空参发射引擎）。壳不接时退回 sendChat("/name")。
   */
  onPrefill?: (text: string) => void;
}

export function XlbCommandPalette({ api, activeSid, open, onOpenChange, onPrefill }: XlbCommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [catalog, setCatalog] = useState<XlbCommandCatalog>({ groups: [] });
  const [cursor, setCursor] = useState(0);
  const [copied, setCopied] = useState<string | null>(null);
  const selectedRef = useRef<HTMLDivElement>(null);
  const copyResetRef = useRef<number>(0);

  // ⌘K / Ctrl+K 开/关（OMP 同款键位, 全局监听挂在面板自身 → 壳无需再挂）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k" && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        onOpenChange(!open);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onOpenChange]);

  // 每次开面板: 重置过滤/游标 + 拉全量目录（listCommandCatalog 内部已降级 {groups: []}）
  useEffect(() => {
    if (!open) return;
    setQuery("");
    setCursor(0);
    setCopied(null);
    let alive = true;
    api.listCommandCatalog().then((c) => alive && setCatalog(c));
    return () => {
      alive = false;
    };
  }, [open, api]);

  const q = query.trim().toLowerCase();

  useEffect(() => setCursor(0), [q]);

  const groups = catalog.groups
    .map((g) => ({
      title: g.title,
      commands: g.commands.filter(
        (c) => !q || c.name.startsWith(q) || c.name.includes(q) || c.desc.toLowerCase().includes(q),
      ),
    }))
    .filter((g) => g.commands.length > 0);
  const entries: Cmd[] = groups.flatMap((g) => g.commands);
  const selected = entries.length ? Math.min(cursor, entries.length - 1) : 0;

  useEffect(() => {
    selectedRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [selected, entries.length]);

  const activate = async (cmd: Cmd) => {
    if (cmd.executable && activeSid) {
      // 2026-10-26 批 C: ⚡ engine 行 → 预填输入框（补任务文本再发送）, 不退化成品发射空参
      if (cmd.engine && onPrefill) {
        onPrefill(`/${cmd.name} `);
        onOpenChange(false);
        return;
      }
      await api.sendChat(activeSid, `/${cmd.name}`, true);
      onOpenChange(false);
      return;
    }
    // REPL-only（或无活动会话）→ 复制命令, 去 CLI 终端粘贴执行
    const ok = await copyText(`/${cmd.name}`);
    if (ok) {
      setCopied(cmd.name);
      window.clearTimeout(copyResetRef.current);
      copyResetRef.current = window.setTimeout(() => setCopied(null), 2500);
    }
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      onOpenChange(false);
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      setCursor(entries.length ? (selected + 1) % entries.length : 0);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setCursor(entries.length ? (selected - 1 + entries.length) % entries.length : 0);
    } else if (e.key === "Enter") {
      e.preventDefault();
      const entry = entries[selected];
      if (entry) void activate(entry);
    }
  };

  if (!open) return null;

  const row = (key: string, index: number, cmd: Cmd, right: React.ReactNode) => (
    <div
      key={key}
      ref={index === selected ? selectedRef : undefined}
      role="button"
      tabIndex={-1}
      onClick={() => void activate(cmd)}
      // mousemove, not mouseenter: rows shifting under a resting pointer must not steal the keyboard selection.
      onMouseMove={() => setCursor(index)}
      className={cn(
        "flex w-full cursor-default items-center gap-3 rounded-xl px-3 py-2 text-left",
        index === selected ? "bg-raised" : "hover:bg-raised/50",
      )}
    >
      {cmd.engine ? (
        <Zap size={16} className="shrink-0 text-accent" />
      ) : cmd.executable ? (
        <Slash size={16} className="shrink-0 text-ink-secondary" />
      ) : (
        <Terminal size={16} className="shrink-0 text-ink-secondary" />
      )}
      <span className="shrink-0 font-mono text-[14px] font-medium text-ink">/{cmd.name}</span>
      {cmd.example && (
        <span
          className="max-w-[38%] shrink-0 truncate font-mono text-[11px] text-ink-tertiary"
          title={cmd.example}
        >
          {cmd.example}
        </span>
      )}
      {cmd.desc && <span className="min-w-0 truncate text-[12.5px] text-ink-secondary">{cmd.desc}</span>}
      <span className="ml-auto flex shrink-0 items-center gap-2">{right}</span>
    </div>
  );

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/50 p-6 pt-[14vh]"
      onMouseDown={(e) => e.target === e.currentTarget && onOpenChange(false)}
      onKeyDown={onKeyDown}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="命令面板"
        className="flex max-h-[min(480px,70vh)] w-full max-w-[560px] flex-col overflow-hidden rounded-xl border border-hairline/50 bg-card shadow-2xl shadow-black/60"
      >
        <div className="flex items-center gap-3 border-b border-hairline/40 px-4 py-3">
          <Search size={16} className="shrink-0 text-ink-secondary" />
          <input
            autoFocus
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索 CLI 命令（在壳里执行 / 复制到 CLI 端）…"
            aria-label="搜索命令"
            className="w-full bg-transparent text-[14px] text-ink placeholder:text-ink-secondary focus:outline-none"
          />
          <kbd className="shrink-0 rounded-md border border-hairline/40 px-1.5 py-0.5 text-[11px] text-ink-secondary">
            esc
          </kbd>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-2">
          {entries.length === 0 && (
            <div className="px-3 py-6 text-center text-[13px] text-ink-secondary">
              {catalog.note ? catalog.note : q ? `没有匹配的命令` : "暂无命令目录"}
            </div>
          )}
          {groups.map((g) => (
            <div key={g.title}>
              <div className="px-3 pb-1 pt-2 text-[11px] font-medium uppercase tracking-[0.08em] text-ink-secondary">
                {g.title}
              </div>
              {g.commands.map((cmd) => {
                const index = entries.indexOf(cmd);
                return row(`cmd:${cmd.name}`, index, cmd, cmd.executable ? (
                  cmd.engine ? (
                    <span className="rounded-full bg-raised px-2 py-0.5 text-[11px] text-accent">⚡ LLM 任务</span>
                  ) : (
                    <span className="rounded-full bg-raised px-2 py-0.5 text-[11px] text-ink-secondary">在壳里执行</span>
                  )
                ) : copied === cmd.name ? (
                  <span className="flex items-center gap-1 text-[11px] text-accent">
                    <Check size={12} /> 已复制, 去 CLI 终端粘贴执行
                  </span>
                ) : (
                  <>
                    <span className="rounded-full bg-raised px-2 py-0.5 text-[11px] text-ink-secondary">→ CLI 端</span>
                    <button
                      type="button"
                      title="复制命令到剪贴板"
                      aria-label={`复制 /${cmd.name}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        void activate(cmd);
                      }}
                      className="flex size-6 items-center justify-center rounded-full text-ink-tertiary hover:bg-ink/10 hover:text-ink"
                    >
                      <Copy size={13} strokeWidth={1.5} />
                    </button>
                  </>
                ));
              })}
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
