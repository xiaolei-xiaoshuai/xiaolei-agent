/**
 * PlazaView — M3 插件市场（取 OMB catalog 的视觉语言，数据 = 小雷版三通道插件）。
 * 卡片：名称/描述/通道徽章/6 可插拔面 chips/sandbox·启停标记；搜索 + 通道 + 面 三向过滤。
 */
import { useMemo, useState, type ReactNode } from "react";
import { Puzzle, ShieldCheck, Power } from "lucide-react";
import { type XlbPluginRow } from "../xlb-api";
import { CARD, Badge, EmptyState, LoadingCards, SectionTitle, SearchBox, chipRow } from "./ViewKit";

const CHANNEL_LABEL: Record<string, string> = {
  bundled: "内置样例",
  user: "用户目录",
  "entry-point": "pip 安装",
  unknown: "未知",
};
const FACETS = ["tool", "mcp", "skill", "llm", "memory", "cli"] as const;

/** 2026-10-26 批 2: 原生 select 皮肤化（保留原生行为/可访问性, 只换壳：
 *  PILL 圆角 + appearance:none + 自绘 ▾ + 皮肤 token; 下拉列表是 OS 绘制, 不强求） */
function SkinSelect({
  value,
  onChange,
  label,
  children,
}: {
  value: string;
  onChange: (v: string) => void;
  label: string;
  children: ReactNode;
}) {
  return (
    <div style={{ position: "relative" }}>
      <select
        value={value}
        onChange={(e) => onChange(e.target.value)}
        aria-label={label}
        style={{
          appearance: "none",
          fontSize: 12,
          color: "var(--color-ink)",
          background: "var(--color-inset)",
          border: "1px solid var(--color-hairline)",
          borderRadius: 999,
          padding: "5px 28px 5px 14px",
          cursor: "pointer",
        }}
      >
        {children}
      </select>
      <span
        aria-hidden="true"
        style={{
          position: "absolute",
          right: 10,
          top: "50%",
          transform: "translateY(-50%)",
          pointerEvents: "none",
          color: "var(--color-ink-tertiary)",
          fontSize: 10,
        }}
      >
        ▾
      </span>
    </div>
  );
}

export function PlazaView({ plugins, loading, note }: { plugins: XlbPluginRow[]; loading: boolean; note?: string }) {
  const [q, setQ] = useState("");
  const [channel, setChannel] = useState<string>("all");
  const [facet, setFacet] = useState<string>("all");

  const filtered = useMemo(() => {
    const query = q.trim().toLowerCase();
    return plugins.filter((p) => {
      if (channel !== "all" && p.channel !== channel) return false;
      if (facet !== "all" && !(p.facets ?? []).includes(facet)) return false;
      if (query && !`${p.name} ${p.description ?? ""}`.toLowerCase().includes(query)) return false;
      return true;
    });
  }, [plugins, q, channel, facet]);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <SectionTitle icon={<Puzzle size={16} />} title="插件市场" meta={`${plugins.length} 个插件 · 三通道（bundled / 用户 / pip）`} />
      <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
        <div style={{ flex: 1, minWidth: 220 }}>
          <SearchBox value={q} onChange={setQ} placeholder="搜索插件名 / 描述…" />
        </div>
        <SkinSelect value={channel} onChange={setChannel} label="通道过滤">
          <option value="all">全部通道</option>
          <option value="bundled">内置样例</option>
          <option value="user">用户目录</option>
          <option value="entry-point">pip 安装</option>
        </SkinSelect>
        <SkinSelect value={facet} onChange={setFacet} label="能力面过滤">
          <option value="all">全部能力面</option>
          {FACETS.map((f) => (
            <option key={f} value={f}>
              {f}
            </option>
          ))}
        </SkinSelect>
      </div>

      {loading ? (
        <LoadingCards count={6} />
      ) : plugins.length === 0 ? (
        <EmptyState text="暂无插件数据" sub={note ?? "后端 /api/extensions/plugins 不可用（优雅降级空表）"} />
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(250px, 1fr))", gap: 10 }}>
          {filtered.map((p) => (
            <div key={p.name} style={{ ...CARD, padding: "12px 14px", display: "flex", flexDirection: "column", gap: 8 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <div style={{ fontWeight: 600, fontSize: 14, color: "var(--color-ink)", flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {p.name}
                </div>
                {p.sandbox && <ShieldCheck size={14} aria-label="沙盒" style={{ color: "var(--color-success, #3f9d6b)" }} />}
                {p.enabled === false && <Power size={13} aria-label="未启用" style={{ color: "var(--color-ink-tertiary)" }} />}
              </div>
              {p.description ? (
                <div style={{ fontSize: 12, color: "var(--color-ink-secondary)", lineHeight: 1.5, minHeight: 34 }}>
                  {p.description}
                </div>
              ) : null}
              {chipRow(p.facets ?? [])}
              <div style={{ display: "flex", gap: 6, marginTop: "auto" }}>
                <Badge tone="accent">{CHANNEL_LABEL[p.channel] ?? p.channel}</Badge>
                {p.version ? <Badge>v{p.version}</Badge> : null}
              </div>
            </div>
          ))}
        </div>
      )}
      {!loading && filtered.length === 0 && plugins.length > 0 && <EmptyState text="没有符合过滤条件的插件" sub="清空搜索/通道/能力面再试" />}
    </div>
  );
}
