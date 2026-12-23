/**
 * PulseView — M3 仪表盘：会话/工具/LLM 统计 + 24h 延迟柱状（纯 CSS，无图表库）+ provider 健康。
 * 数据 = /api/extensions/dashboard（账本+JSONL 聚合）+ /api/providers/health（已有 M1.7）。
 */
import { Activity, TrendingUp } from "lucide-react";
import { type XlbDashboard, type XlbProviderHealth } from "../xlb-api";
import { CARD, Badge, EmptyState, LoadingCards, SectionTitle } from "./ViewKit";

function StatBox({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div style={{ ...CARD, padding: "12px 14px", flex: "1 1 140px" }}>
      <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>{label}</div>
      <div style={{ fontSize: 22, fontWeight: 700, color: "var(--color-ink)", marginTop: 4, fontVariantNumeric: "tabular-nums" }}>{value}</div>
      {sub ? <div style={{ fontSize: 11, color: "var(--color-ink-secondary)", marginTop: 2 }}>{sub}</div> : null}
    </div>
  );
}

/** 24h / 10min 桶的延迟柱状（每桶两根细柱：ok 成功数 / fail 失败数，高度按当桶中位延迟缩放） */
function LatencyBars({ bars }: { bars: XlbDashboard["latency_bars"] }) {
  if (!bars.length) {
    return <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)", padding: "24px 0" }}>近 24h 无 LLM 调用记录（llm_latency.jsonl 为空）</div>;
  }
  const maxOk = Math.max(1, ...bars.map((b) => b.ok));
  return (
    <div>
      <div style={{ display: "flex", alignItems: "flex-end", gap: 3, height: 96 }}>
        {bars.map((b) => (
          <div
            key={b.ts}
            title={`${new Date(b.ts * 1000).toLocaleString()} · 成功 ${b.ok}（中位 ${Math.round(b.median_ms / 1000) / 1000}s）· 失败 ${b.fail}`}
            style={{
              flex: 1,
              display: "flex",
              alignItems: "flex-end",
              gap: 1,
              height: "100%",
            }}
          >
            <div style={{ flex: 1, height: `${Math.max(4, (b.ok / maxOk) * 100)}%`, borderRadius: 2, background: "var(--color-accent)", opacity: b.ok ? 0.9 : 0.15 }} />
            <div style={{ flex: 1, height: `${Math.max(4, (b.fail / maxOk) * 100)}%`, borderRadius: 2, background: "var(--color-danger)", opacity: b.fail ? 0.85 : 0.1 }} />
          </div>
        ))}
      </div>
      <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--color-ink-tertiary)", marginTop: 6, fontVariantNumeric: "tabular-nums" }}>
        <span>{new Date(bars[0].ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</span>
        <span style={{ display: "inline-flex", gap: 10 }}>
          {/* 2026-10-26 批 2: 字符 ▮ 色块 → 真 div 色块（跟皮肤色, 高 DPI 不糊） */}
          <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
            <span aria-hidden="true" style={{ width: 8, height: 8, borderRadius: 2, background: "var(--color-accent)", opacity: 0.9 }} />
            成功次数
          </span>
          <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
            <span aria-hidden="true" style={{ width: 8, height: 8, borderRadius: 2, background: "var(--color-danger)", opacity: 0.85 }} />
            失败
          </span>
        </span>
        <span>{new Date(bars[bars.length - 1].ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</span>
      </div>
    </div>
  );
}

export function PulseView({ dashboard, health, loading, note }: {
  dashboard: XlbDashboard | null;
  health: XlbProviderHealth | null;
  loading: boolean;
  note?: string;
}) {
  if (loading) return <LoadingCards count={4} />;
  if (!dashboard && !health) {
    return (
      <EmptyState
        text="暂无仪表盘数据"
        sub={note ?? "后端 /api/extensions/dashboard 与 /api/providers/health 均不可用（优雅降级）"}
      />
    );
  }
  const d = dashboard;
  const llm = d?.llm_calls_24h;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <SectionTitle icon={<Activity size={16} />} title="Pulse" meta="会话账本 + LLM 延迟 + provider 健康（近 24h）" />
      <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
        <StatBox label="今日会话" value={String(d?.sessions_today ?? 0)} sub={`近 60 天 ${d?.sessions_total ?? 0}`} />
        <StatBox label="24h 工具调用" value={String(d?.tool_calls_24h ?? 0)} />
        <StatBox
          label="24h LLM 调用"
          value={llm ? `${llm.ok + llm.fail}` : "0"}
          sub={llm ? `成功 ${llm.ok} / 失败 ${llm.fail}` : undefined}
        />
      </div>

      <div style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 10 }}>
          <TrendingUp size={14} style={{ color: "var(--color-accent)" }} />
          <span style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)" }}>LLM 调用 · 24h / 10min 桶</span>
        </div>
        <LatencyBars bars={d?.latency_bars ?? []} />
      </div>

      {health && (
        <div style={{ ...CARD, padding: "12px 14px" }}>
          <div style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)", marginBottom: 10 }}>Provider 健康（3min 窗口）</div>
          {health.providers.length === 0 ? (
            <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>窗口内无调用（发一轮聊天即亮灯）</div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {health.providers.map((p) => (
                <div key={p.provider} style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12 }}>
                  <code style={{ fontFamily: "ui-monospace, monospace", color: "var(--color-ink)" }}>{p.provider}</code>
                  <Badge tone={p.success_3min > 0 ? "ok" : "warn"}>{p.success_3min > 0 ? "正常" : "无成功"}</Badge>
                  <span style={{ color: "var(--color-ink-tertiary)" }}>3min 成功 {p.success_3min} · 在飞 {p.inflight} · 队列 {p.queue_depth} · {p.rpm_eff} rpm</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
