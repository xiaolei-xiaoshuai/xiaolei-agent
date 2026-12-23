/**
 * ViewKit — M3 扩展广场共享设计件（皮肤 token 驱动，8 套 skin 全适配）。
 *
 * 取 OMB 的视觉语言（glass 卡片 / pill / 圆角 / 发丝线），不搬 OMB 数据层：
 * 所有颜色只走 var(--color-*)，不写死色值 → applySkin() 换肤即时生效。
 */
import { type ReactNode } from "react";
import { Search, Inbox } from "lucide-react";

export const CARD: React.CSSProperties = {
  background: "var(--color-card)",
  border: "1px solid var(--color-hairline)",
  borderRadius: 12,
};

export const PILL: React.CSSProperties = {
  display: "inline-flex",
  alignItems: "center",
  gap: 4,
  fontSize: 11,
  lineHeight: "18px",
  padding: "0 8px",
  borderRadius: 999,
  border: "1px solid var(--color-hairline)",
  color: "var(--color-ink-secondary)",
  background: "var(--color-inset)",
  whiteSpace: "nowrap",
};

export function SectionTitle({ icon, title, meta }: { icon?: ReactNode; title: string; meta?: ReactNode }) {
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 8, margin: "0 2px 10px" }}>
      {icon}
      <h2 style={{ fontSize: 15, fontWeight: 600, margin: 0, color: "var(--color-ink)" }}>{title}</h2>
      {meta ? <span style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>{meta}</span> : null}
    </div>
  );
}

export function SearchBox({ value, onChange, placeholder }: { value: string; onChange: (v: string) => void; placeholder?: string }) {
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        padding: "7px 12px",
        background: "var(--color-inset)",
        border: "1px solid var(--color-hairline)",
        borderRadius: 10,
        color: "var(--color-ink-secondary)",
      }}
    >
      <Search size={14} aria-hidden />
      <input
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder ?? "搜索…"}
        style={{
          flex: 1,
          border: "none",
          outline: "none",
          background: "transparent",
          color: "var(--color-ink)",
          fontSize: 13,
          fontFamily: "inherit",
        }}
      />
    </div>
  );
}

/** 降级空态：后端不可用 / 无数据 */
export function EmptyState({ text, sub }: { text: string; sub?: string }) {
  return (
    <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 6, padding: "56px 20px", color: "var(--color-ink-tertiary)" }}>
      <Inbox size={26} aria-hidden />
      <div style={{ fontSize: 13, color: "var(--color-ink-secondary)" }}>{text}</div>
      {sub ? <div style={{ fontSize: 12 }}>{sub}</div> : null}
    </div>
  );
}

/** 加载态（骨架 shimmer, 3 张卡片）。
 *  动画复用 OMB `shimmer` keyframe（styles.css L1449, 主应用全量引入）——
 *  旧的本地私有 shimmer keyframe（无 reduced-motion 守卫）已撤;
 *  守卫按 styles.css L1488-1515 双保险模式（media + [data-reduced-motion] 属性,
 *  关闭时保留静态灰底渐变, 不闪） */
export function LoadingCards({ count = 3 }: { count?: number }) {
  return (
    <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(240px, 1fr))", gap: 10 }}>
      {Array.from({ length: count }, (_, i) => (
        <div
          key={i}
          className="xlb-skel"
          style={{
            ...CARD,
            height: 86,
            opacity: 0.6,
            background: `linear-gradient(100deg, var(--color-inset) 40%, var(--color-card) 50%, var(--color-inset) 60%)`,
            backgroundSize: "200% 100%",
          }}
        />
      ))}
      <style>{`
        .xlb-skel { animation: shimmer 1.4s linear infinite; }
        @media (prefers-reduced-motion: reduce) { .xlb-skel { animation: none; } }
        :root[data-reduced-motion="true"] .xlb-skel { animation: none !important; }
      `}</style>
    </div>
  );
}

/** 徽章（通道/来源/状态；tone 走语义色） */
export function Badge({ children, tone = "default" }: { children: ReactNode; tone?: "default" | "ok" | "warn" | "accent" }) {
  const colors: Record<string, string> = {
    default: "var(--color-ink-secondary)",
    ok: "var(--color-success, #3f9d6b)",
    warn: "var(--color-warning, #c78a2c)",
    accent: "var(--color-accent)",
  };
  return <span style={{ ...PILL, color: colors[tone] }}>{children}</span>;
}

export function chipRow(items: string[]): ReactNode {
  return (
    <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
      {items.map((c) => (
        <Badge key={c}>{c}</Badge>
      ))}
    </div>
  );
}
