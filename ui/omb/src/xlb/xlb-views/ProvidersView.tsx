/**
 * ProvidersView — M3 模型 provider 矩阵（数据源 = provider_registry，内置 + 插件桥接）。
 * 设计语言 = OMB glass 卡片 + pill：可用性徽章 / 能力 chips / 默认模型（点卡片 = 切到该 provider 的默认模型）。
 * 真实数据源（不是 349 专家 —— 那条 System B 路径已随主线删除，见 xlb-api.ts 注释）。
 */
import { useMemo, useState } from "react";
import { Cpu, Check, X } from "lucide-react";
import { type XlbProviderRow } from "../xlb-api";
import { CARD, Badge, EmptyState, LoadingCards, SectionTitle, SearchBox } from "./ViewKit";

export function ProvidersView({ providers, loading, note, onPick }: {
  providers: XlbProviderRow[];
  loading: boolean;
  note?: string;
  /** 点卡片 = 把当前会话模型切到该 provider 的默认模型（XlbShell 负责 patch） */
  onPick: (p: XlbProviderRow) => void;
}) {
  const [q, setQ] = useState("");
  const filtered = useMemo(() => {
    const query = q.trim().toLowerCase();
    return providers.filter((p) =>
      !query ||
      `${p.name} ${p.display_name} ${p.default_model} ${p.model_keyword}`.toLowerCase().includes(query));
  }, [providers, q]);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <SectionTitle icon={<Cpu size={16} />} title="模型 Provider" meta={`${providers.length} 个档案 · 内置 + 插件桥接 · 点卡片切换会话模型`} />
      <SearchBox value={q} onChange={setQ} placeholder="搜索 provider / 模型 / 路由关键字…" />
      {loading ? (
        <LoadingCards count={4} />
      ) : providers.length === 0 ? (
        <EmptyState text="暂无 provider 档案" sub={note ?? "后端 /api/extensions/providers 不可用（优雅降级空表）"} />
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(260px, 1fr))", gap: 10 }}>
          {filtered.map((p) => (
            <button
              key={p.name}
              onClick={() => onPick(p)}
              disabled={!p.available && !p.default_model}
              title={p.available ? `切到 ${p.default_model || p.name}` : "缺凭据（env 未配），仅展示"}
              style={{
                ...CARD,
                padding: "12px 14px",
                textAlign: "left",
                cursor: p.available ? "pointer" : "default",
                opacity: p.available ? 1 : 0.6,
                transition: "transform 120ms, border-color 120ms",
              }}
              onMouseEnter={(e) => { if (p.available) e.currentTarget.style.borderColor = "var(--color-accent)"; }}
              onMouseLeave={(e) => { e.currentTarget.style.borderColor = "var(--color-hairline)"; }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <div style={{ fontSize: 14, fontWeight: 600, color: "var(--color-ink)", flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {p.display_name || p.name}
                </div>
                {p.available ? (
                  <Badge tone="ok"><Check size={11} /> 可用</Badge>
                ) : (
                  <Badge tone="warn"><X size={11} /> 缺凭据</Badge>
                )}
              </div>
              {p.default_model ? (
                <code style={{ fontSize: 12, color: "var(--color-accent)", fontFamily: "ui-monospace, monospace", marginTop: 6, display: "block" }}>
                  {p.default_model}
                </code>
              ) : null}
              <div style={{ display: "flex", flexWrap: "wrap", gap: 4, marginTop: 8 }}>
                {p.model_keyword ? <Badge>路由 "{p.model_keyword}"</Badge> : null}
                {p.supports_vision ? <Badge>vision</Badge> : null}
                {p.force_non_stream ? <Badge>非流式</Badge> : null}
                {p.model_passthrough ? <Badge>模型透传</Badge> : null}
                {p.auth_type !== "api_key" ? <Badge>{p.auth_type}</Badge> : null}
              </div>
            </button>
          ))}
        </div>
      )}
      {!loading && filtered.length === 0 && providers.length > 0 && <EmptyState text="没有匹配的 provider" sub="清空搜索再试" />}
    </div>
  );
}
