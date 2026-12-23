/**
 * xlb-apps-panel — 壳 Apps 玻璃面板（2026-10-26 任务#24，OMB PluginsPanel 玻璃骨架移植）。
 *
 * 骨架（只读快照 @2026-10-26）: ui/omb/src/components/PluginsPanel.tsx
 *   L571-586 玻璃弹层 frame（glass-popup-frame + glassPopupFrameStyle() +
 *             glass-scrim 兄弟层 + glass-surface glass-popup animate-pop-in rounded-[24px] 对话框）
 *   L588-660  header（filter pills + 刷新 + X 关闭 + 搜索框 rounded-full bg-control/70 + chips）
 *   L783/L1109 卡片网格（grid grid-cols-1 items-start gap-x-6 gap-y-1 @xl:grid-cols-2）
 *   L892-966  tile（avatar + 名称 + 状态徽标 + 描述 + ps-[52px] 次级行）
 * OMB 数据层**不移植**（其第三方 connector 清单 / /api/connectors / 授权轮询）：
 * xlb 数据 = 自有只读后端 listPlugins()（三通道插件 + 6 可插拔面）+
 * listMcp()（config/mcp_servers.yml ∪ 插件注册；connected 恒 null，无 connect 端点）
 * → 本面板只读展示 + 「CLI /mcp 连接」引导，卡片右侧无动作按钮（OMB 该槽位放的是 connect）。
 * 不引 OMB 运行时重依赖（主 UI 状态库 / i18n 查表库 / connector 动作模块）。
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { Loader2, Puzzle, RefreshCw, Search, Server, X } from "lucide-react";
import { cn } from "@/lib/cn";
import { glassPopupFrameStyle } from "@/lib/glass-popup";
import type { XlbMcp, XlbMcpServerRow, XlbPluginRow, XlbPlugins, XlbSessionApi } from "./xlb-api";

export type XlbAppsSurface = "plugins" | "mcp";

/** 壳面板只用两个只读端点（listPlugins/listMcp 由 XlbSessionApi 提供） */
type AppsApi = Pick<XlbSessionApi, "listPlugins" | "listMcp">;

const CHANNEL_LABEL: Record<XlbPluginRow["channel"], string> = {
  bundled: "内置",
  user: "用户",
  "entry-point": "pip 入口",
  unknown: "未知来源",
};

/** 6 可插拔面（plugin.yaml facets）→ 中文 chip 标签 */
const FACET_LABEL: Record<string, string> = {
  tool: "工具",
  mcp: "MCP",
  skill: "技能",
  llm: "模型",
  memory: "记忆",
  cli: "CLI",
};

const TRANSPORT_LABEL: Record<XlbMcpServerRow["transport"], string> = {
  stdio: "stdio",
  http: "http",
  unknown: "未知",
};

/** OMB header pill（L598-601）同款基础皮 */
const PILL = "inline-flex h-8 shrink-0 items-center gap-2 rounded-full px-2.5 text-[13px] font-medium leading-5 transition-colors";
const PILL_ON = "bg-raised text-ink";
const PILL_OFF = "text-ink-secondary hover:bg-raised/60 hover:text-ink";

function emptyBlock(title: string, body: string) {
  return (
    <div className="flex min-h-40 flex-col items-center justify-center text-center">
      <div className="text-[14px] font-medium text-ink">{title}</div>
      <div className="mt-1 text-[12.5px] text-ink-secondary">{body}</div>
    </div>
  );
}

/** 插件 tile（OMB renderTile L892-966 骨架：avatar 首字母替代 ServiceIcon；右侧槽位无动作钮） */
function PluginTile({ p }: { p: XlbPluginRow }) {
  return (
    <div data-xlb-app-tile={p.name} className="flex min-w-0 flex-col rounded-xl px-2 py-2 transition-colors hover:bg-raised/40">
      <div className="flex items-center gap-3">
        <span
          aria-hidden="true"
          className="flex size-10 shrink-0 items-center justify-center rounded-[10px] bg-control/70 text-[15px] font-semibold text-accent"
        >
          {p.name.slice(0, 1).toUpperCase()}
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="truncate text-[14px] font-semibold leading-5 text-ink">{p.name}</span>
            <span className="shrink-0 rounded-full bg-control/70 px-2 py-0.5 text-[11px] font-medium leading-4 text-ink-secondary">
              {CHANNEL_LABEL[p.channel]}
            </span>
            {p.sandbox && (
              <span className="shrink-0 rounded-full bg-control/70 px-2 py-0.5 text-[11px] font-medium leading-4 text-ink-secondary">
                沙盒
              </span>
            )}
            {p.version && <span className="shrink-0 text-[11px] tabular-nums text-ink-tertiary">v{p.version}</span>}
          </div>
          <div className={cn("truncate text-[12.5px] leading-[18px]", p.description ? "text-ink-secondary" : "text-ink-tertiary")}>
            {p.description ?? "无描述"}
          </div>
        </div>
      </div>
      {p.facets.length > 0 && (
        <div className="mt-1 flex flex-wrap gap-1 ps-[52px]">
          {p.facets.map((f) => (
            <span key={f} className="rounded-full bg-inset px-2 py-0.5 text-[11px] leading-4 text-ink-secondary">
              {FACET_LABEL[f] ?? f}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

/** MCP server tile（只读：展示 transport/command/url/tool_count；无 connect 动作；XlbMcpServerRow 无 description 字段） */
function McpTile({ s }: { s: XlbMcpServerRow }) {
  const target = s.command ?? s.url;
  return (
    <div data-xlb-app-tile={`mcp:${s.name}`} className="flex min-w-0 flex-col rounded-xl px-2 py-2 transition-colors hover:bg-raised/40">
      <div className="flex items-center gap-3">
        <span aria-hidden="true" className="flex size-10 shrink-0 items-center justify-center rounded-[10px] bg-control/70 text-accent">
          <Server size={18} />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="truncate text-[14px] font-semibold leading-5 text-ink">{s.name}</span>
            <span className="shrink-0 rounded-full bg-control/70 px-2 py-0.5 text-[11px] font-medium leading-4 text-ink-secondary">
              {TRANSPORT_LABEL[s.transport]}
            </span>
            {typeof s.tool_count === "number" && s.tool_count > 0 && (
              <span className="shrink-0 text-[11px] tabular-nums text-ink-tertiary">{s.tool_count} 工具</span>
            )}
          </div>
          <div className="truncate text-[12.5px] leading-[18px] text-ink-tertiary">只读配置（xlb 面板不实际连接）</div>
        </div>
      </div>
      {target && (
        <div className="mt-1 ps-[52px]">
          <code className="block max-w-full truncate rounded-md bg-inset px-2 py-1 text-[11.5px] text-ink-secondary" title={target}>
            {target}
          </code>
        </div>
      )}
    </div>
  );
}

/** OMB PluginsPanel 玻璃骨架的壳版（两个 filter 面：插件 / MCP servers） */
export function XlbAppsPanel({
  api,
  open,
  surface,
  onSurface,
  onClose,
}: {
  api: AppsApi;
  open: boolean;
  surface: XlbAppsSurface;
  onSurface: (s: XlbAppsSurface) => void;
  onClose: () => void;
}) {
  const [plugins, setPlugins] = useState<XlbPlugins | null>(null);
  const [mcp, setMcp] = useState<XlbMcp | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [facet, setFacet] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [p, m] = await Promise.all([api.listPlugins(), api.listMcp()]);
      setPlugins(p);
      setMcp(m);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载失败");
    } finally {
      setLoading(false);
    }
  }, [api]);

  // 打开即重置过滤并拉数（面板是模态弹层，每次打开都是新会话状态）
  useEffect(() => {
    if (open) {
      setQuery("");
      setFacet(null);
      void refresh();
    }
  }, [open, refresh]);

  // Esc 关（dialog 惯例；壳自持开关，不走 OMB store）
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  /** 插件 6 可插拔面并集（chips = OMB category chips 的 xlb 对应物） */
  const facets = useMemo(() => {
    const set = new Set<string>();
    for (const p of plugins?.plugins ?? []) for (const f of p.facets) set.add(f);
    return [...set].sort();
  }, [plugins]);

  const q = query.trim().toLowerCase();
  const shownPlugins = (plugins?.plugins ?? []).filter((p) => {
    if (facet !== null && !p.facets.includes(facet)) return false;
    if (!q) return true;
    return [p.name, p.description ?? "", CHANNEL_LABEL[p.channel], ...p.facets.map((f) => FACET_LABEL[f] ?? f)]
      .join(" ")
      .toLowerCase()
      .includes(q);
  });
  const shownMcp = (mcp?.servers ?? []).filter((s) => {
    if (!q) return true;
    return [s.name, s.command ?? "", s.url ?? "", TRANSPORT_LABEL[s.transport]]
      .join(" ")
      .toLowerCase()
      .includes(q);
  });

  if (!open) return null;

  const note = surface === "plugins" ? plugins?.note : mcp?.note;
  const shown = surface === "plugins" ? shownPlugins : shownMcp;

  return (
    <div
      className="glass-popup-frame"
      style={glassPopupFrameStyle()}
      onMouseDown={(event) => event.target === event.currentTarget && onClose()}
    >
      {/* A sibling, not the parent: a backdrop-filter on an ancestor would stop the pop-up's own glass from seeing the app behind it. */}
      <div aria-hidden="true" className="glass-scrim pointer-events-none absolute inset-0" />
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Apps"
        tabIndex={-1}
        className="glass-surface glass-popup animate-pop-in relative flex max-w-[780px] flex-col overflow-hidden rounded-[24px]"
      >
        <header className="flex flex-col gap-4 px-5 pb-4 pt-5 sm:px-7 sm:pt-6">
          <div>
            <div className="flex items-center justify-between gap-3">
              <h2 className="min-w-0 truncate text-[20px] font-semibold leading-7 tracking-[-0.01em] text-ink">Apps</h2>
              <div className="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  onClick={() => void refresh()}
                  disabled={loading}
                  title="刷新"
                  aria-label="刷新"
                  className="flex size-8 items-center justify-center rounded-full text-ink-secondary hover:bg-raised hover:text-ink disabled:opacity-50"
                >
                  <RefreshCw size={16} className={cn(loading && "animate-spin")} />
                </button>
                <button
                  type="button"
                  onClick={onClose}
                  aria-label="关闭"
                  className="flex size-8 items-center justify-center rounded-full text-ink-secondary hover:bg-raised hover:text-ink"
                >
                  <X size={18} />
                </button>
              </div>
            </div>
            <p className="mt-0.5 text-[13px] leading-5 text-ink-secondary">
              小雷后端注册的插件与 MCP 服务器（只读；连接 / 断开走 CLI /mcp）
            </p>
          </div>
          <div className="flex items-center gap-2">
            <label className="flex h-9 min-w-0 flex-1 items-center gap-2.5 rounded-full bg-control/70 px-3.5 focus-within:ring-1 focus-within:ring-accent">
              <Search size={15} className="shrink-0 text-ink-secondary" />
              <input
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="搜索插件、MCP 服务器…"
                className="min-w-0 flex-1 bg-transparent text-[14px] text-ink outline-none placeholder:text-ink-tertiary"
              />
            </label>
            <div className="flex shrink-0 items-center gap-1.5" role="group" aria-label="面板面">
              {(["plugins", "mcp"] as const).map((s) => (
                <button
                  key={s}
                  type="button"
                  data-xlb-apps-surface={s}
                  aria-pressed={surface === s}
                  onClick={() => onSurface(s)}
                  className={cn(PILL, surface === s ? PILL_ON : PILL_OFF)}
                >
                  {s === "plugins" ? <Puzzle size={14} aria-hidden="true" /> : <Server size={14} aria-hidden="true" />}
                  <span className="whitespace-nowrap">{s === "plugins" ? "插件" : "MCP 服务器"}</span>
                </button>
              ))}
            </div>
          </div>
          {surface === "plugins" && facets.length > 0 && (
            <div className="flex flex-wrap items-center gap-2" role="group" aria-label="可插拔面筛选">
              <button
                type="button"
                data-xlb-apps-facet="all"
                aria-pressed={facet === null}
                onClick={() => setFacet(null)}
                className={cn(PILL, facet === null ? PILL_ON : PILL_OFF)}
              >
                全部
              </button>
              {facets.map((f) => (
                <button
                  key={f}
                  type="button"
                  data-xlb-apps-facet={f}
                  aria-pressed={facet === f}
                  onClick={() => setFacet(facet === f ? null : f)}
                  className={cn(PILL, facet === f ? PILL_ON : PILL_OFF)}
                >
                  {FACET_LABEL[f] ?? f}
                </button>
              ))}
            </div>
          )}
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto px-5 pb-7 sm:px-7">
          {error && <div role="alert" className="mb-3 rounded-xl bg-danger/10 px-3 py-2 text-[12px] text-danger">{error}</div>}
          {note && (
            <div className="mb-3 rounded-xl bg-control/50 px-4 py-3 text-[12.5px] leading-relaxed text-ink-secondary">{note}</div>
          )}
          {loading ? (
            <div className="flex items-center justify-center gap-2 py-24 text-[13px] text-ink-secondary">
              <Loader2 size={14} className="animate-spin" /> 加载扩展…
            </div>
          ) : shown.length === 0 ? (
            emptyBlock(
              surface === "plugins" ? "没有匹配的插件" : "没有匹配的 MCP 服务器",
              surface === "plugins" ? "试试清空搜索框或换一个可插拔面" : "配置源：config/mcp_servers.yml ∪ 插件注册",
            )
          ) : (
            <div className="grid grid-cols-1 items-start gap-x-6 gap-y-1 xl:grid-cols-2">
              {surface === "plugins" ? shownPlugins.map((p) => <PluginTile key={p.name} p={p} />) : shownMcp.map((s) => <McpTile key={s.name} s={s} />)}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
