/**
 * ToolsView — M3 工具浏览（内置 300+ + MCP；搜索/来源 tab/schema 展开）。
 * 影子工具（被内置同义抑制的 MCP 重复实现）灰显 + 标记，不静默消失（可解释性）。
 */
import { useMemo, useState } from "react";
import { Wrench, ChevronRight, Ghost } from "lucide-react";
import { type XlbToolRow } from "../xlb-api";
import { CARD, Badge, EmptyState, LoadingCards, SectionTitle, SearchBox } from "./ViewKit";

const SOURCE_TABS: Array<{ key: string; label: string; match: (t: XlbToolRow) => boolean }> = [
  { key: "all", label: "全部", match: () => true },
  { key: "builtin", label: "内置", match: (t) => t.source === "builtin" },
  { key: "mcp", label: "MCP", match: (t) => t.source === "mcp" },
];
const PAGE = 100;

export function ToolsView({ tools, loading, note, builtinCount, mcpCount }: {
  tools: XlbToolRow[];
  loading: boolean;
  note?: string;
  builtinCount: number;
  mcpCount: number;
}) {
  const [q, setQ] = useState("");
  const [tab, setTab] = useState("all");
  const [limit, setLimit] = useState(PAGE);
  const [open, setOpen] = useState<string | null>(null);

  const filtered = useMemo(() => {
    const query = q.trim().toLowerCase();
    const match = SOURCE_TABS.find((t) => t.key === tab)?.match ?? (() => true);
    return tools.filter((t) => match(t) && (!query || `${t.name} ${t.description ?? ""}`.toLowerCase().includes(query)));
  }, [tools, q, tab]);

  const shown = filtered.slice(0, limit);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <SectionTitle icon={<Wrench size={16} />} title="工具" meta={`${tools.length} 个 · 内置 ${builtinCount} / MCP ${mcpCount}`} />
      <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
        <div style={{ flex: 1, minWidth: 220 }}>
          <SearchBox value={q} onChange={setQ} placeholder="搜索工具名 / 描述…" />
        </div>
        <div style={{ display: "flex", gap: 6 }}>
          {SOURCE_TABS.map((t) => (
            <button
              key={t.key}
              onClick={() => {
                setTab(t.key);
                setLimit(PAGE);
              }}
              style={{
                ...badgeBtnStyle(tab === t.key),
              }}
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>

      {loading ? (
        <LoadingCards count={4} />
      ) : tools.length === 0 ? (
        <EmptyState text="暂无工具数据" sub={note ?? "后端 /api/extensions/tools 不可用（优雅降级空表）"} />
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          {shown.map((t) => {
            const expanded = open === t.name;
            return (
              <div
                key={t.name}
                onClick={() => setOpen(open === t.name ? null : t.name)}
                className="xlb-card-hover"
                style={{
                  ...CARD,
                  padding: "9px 12px",
                  opacity: t.shadowed ? 0.55 : 1,
                  cursor: "pointer",
                }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <ChevronRight size={14} style={{ color: "var(--color-ink-tertiary)", transform: expanded ? "rotate(90deg)" : "none", transition: "transform 120ms" }} />
                  <code style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)", fontFamily: "ui-monospace, monospace" }}>{t.name}</code>
                  <Badge tone={t.source === "builtin" ? "accent" : "default"}>{t.source === "mcp" ? `MCP · ${t.server ?? "?"}` : "内置"}</Badge>
                  {t.shadowed && (
                    <Badge tone="warn">
                      <Ghost size={11} /> 被内置抑制
                    </Badge>
                  )}
                </div>
                {t.description ? (
                  <div style={{ fontSize: 12, color: "var(--color-ink-secondary)", marginTop: 4, paddingLeft: 22, lineHeight: 1.5 }}>{t.description}</div>
                ) : null}
                {expanded && (
                  <pre
                    style={{
                      margin: "8px 0 0 22px",
                      padding: "8px 10px",
                      background: "var(--color-inset)",
                      border: "1px solid var(--color-hairline)",
                      borderRadius: 8,
                      fontSize: 11.5,
                      color: "var(--color-ink-secondary)",
                      overflowX: "auto",
                      fontFamily: "ui-monospace, monospace",
                    }}
                  >
                    {t.param_keys?.length ? t.param_keys.join(" · ") : "（无参数 schema）"}
                  </pre>
                )}
              </div>
            );
          })}
          {filtered.length > limit && (
            <button
              onClick={() => setLimit((l) => l + PAGE)}
              style={{
                alignSelf: "center",
                marginTop: 4,
                fontSize: 12,
                color: "var(--color-accent)",
                background: "transparent",
                border: "1px solid var(--color-hairline)",
                borderRadius: 8,
                padding: "6px 16px",
                cursor: "pointer",
              }}
            >
              显示更多（还有 {filtered.length - limit} 个）
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function badgeBtnStyle(active: boolean): React.CSSProperties {
  return {
    fontSize: 12,
    padding: "5px 12px",
    borderRadius: 999,
    cursor: "pointer",
    color: active ? "var(--color-accent-ink)" : "var(--color-ink-secondary)",
    background: active ? "var(--color-accent)" : "var(--color-inset)",
    border: "1px solid " + (active ? "var(--color-accent)" : "var(--color-hairline)"),
  };
}
