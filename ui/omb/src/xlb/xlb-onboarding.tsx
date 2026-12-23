/**
 * 2026-10-26 批 5: 8 视图首用引导（Spotlight 挖洞 + ProgressDots, 视觉取自 OMB
 * components/onboarding/Spotlight.tsx + ProgressDots.tsx @2026-10-26 快照, 降级版:
 * 不拷 MausAvatar/mascot 全引擎与 lib/onboarding 206 行业务态, 步骤数据自写）。
 *
 * - clip-path evenodd 挖洞 + accent ring（跟随 OMB 的「外层定位 + 内层入场」分层, 不抢 transform）;
 * - 步骤状态机 + 断点走 localStorage `xlb-onboarding-v1`（数值=步序, "done"=完成）,
 *   刷新断点恢复; 完成后不再出现;
 * - prefers-reduced-motion: 挖洞/卡片无过渡, 一帧到位（不挡操作）;
 * - 2026-10-28 loop 批 15 迁移（批次注明）: 批 6「侧栏面板组 8 视图行」→ 面板组撤除收进 ＋ 菜单,
 *   锚点 xlb-rail-* 全作废; 步骤从 9（welcome + 8 视图）迁 3（welcome / 小雷 bot 行 / ＋ 菜单钮）,
 *   锚点 = xlb-bot-row / xlb-plus-menu。菜单项锚点 xlb-menu-* 在菜单关闭时不可见,
 *   故不引为步骤锚点（引导降级居中卡语义保留, 本 3 步锚点皆常驻可见）。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

const LS_KEY = "xlb-onboarding-v1";
export const ONBOARDING_LS_KEY = LS_KEY; // 测试可预设/清理断点
const PAD = 8;

export const XLB_TOUR_STEPS: Array<{ id: string; title: string; body: string; anchor: string | null }> = [
  {
    id: "welcome",
    title: "欢迎，这是小雷版 Agent",
    body: "侧栏只显示小雷（机器人）和它的对话；8 个视图入口全收进侧栏顶端的 ＋ 菜单。跟着下面几步快速认路，随时可跳过。",
    anchor: null,
  },
  {
    id: "bot-row",
    title: "小雷（机器人）",
    body: "点小雷的行展开/收起它的对话，点对话进入。行高亮 = 有对话打开；小雷工作时星舰动。顶栏身份 pill 可再开小雷信息面板（含 JS 编排 per-对话）。",
    anchor: "xlb-bot-row",
  },
  {
    id: "plus-menu",
    title: "＋ 菜单（视图入口）",
    body: "插件市场 / 工具 / 模型 / MCP / Pulse / 编排 / JS 编排 / Apps 面板全在这里；另有新会话与 ⌘K 命令面板。",
    anchor: "xlb-plus-menu",
  },
];

function readState(): number {
  try {
    const raw = localStorage.getItem(LS_KEY);
    if (raw === "done") return -1; // 已完成
    if (raw === null) return 0; // 首次
    const n = Number(raw);
    return Number.isInteger(n) && n >= 0 && n < XLB_TOUR_STEPS.length ? n : 0;
  } catch {
    return 0;
  }
}

export function markOnboardingDone(): void {
  try {
    localStorage.setItem(LS_KEY, "done");
  } catch {
    /* 隐私模式等场景静默 */
  }
}

/** ProgressDots（视觉取自 OMB onboarding/ProgressDots.tsx; 非交互只读版, 皮肤走 token） */
export function XlbProgressDots({ total, index }: { total: number; index: number }) {
  const SLOT = 14;
  const GAP = 5;
  const W = total * SLOT + (total - 1) * GAP;
  return (
    <div aria-hidden="true" style={{ position: "relative", width: W, height: 12, display: "flex" }}>
      <div
        style={{
          position: "absolute",
          left: 0,
          top: "50%",
          height: 6,
          width: SLOT,
          transform: `translate(${index * (SLOT + GAP)}px, -50%)`,
          borderRadius: 999,
          background: "var(--color-accent)",
          transition: "transform .3s cubic-bezier(.22,1,.36,1)",
        }}
      />
      {Array.from({ length: total }, (_, i) => (
        <div key={i} style={{ width: SLOT, height: 12, display: "flex", alignItems: "center", justifyContent: "center" }}>
          <div
            style={{
              width: 6,
              height: 6,
              borderRadius: 999,
              background: i < index ? "var(--color-ink-secondary)" : "var(--color-hairline)",
              opacity: i === index ? 0 : 1,
              transition: "background-color .3s, opacity .3s",
            }}
          />
        </div>
      ))}
    </div>
  );
}

type Rect = { x: number; y: number; w: number; h: number };

function measure(anchor: string | null): Rect | null {
  if (!anchor) return null;
  const all = Array.from(document.querySelectorAll<HTMLElement>(`[data-tour="${anchor}"]`)).filter(
    (el) => el.getClientRects().length > 0,
  );
  const el = all[all.length - 1];
  if (!el) return null;
  const r = el.getBoundingClientRect();
  if (r.width === 0 || r.height === 0 || r.right <= 0 || r.left >= window.innerWidth || r.bottom <= 0 || r.top >= window.innerHeight) return null;
  return { x: r.left - PAD, y: r.top - PAD, w: r.width + PAD * 2, h: r.height + PAD * 2 };
}

function cutout(r: Rect | null): string {
  if (!r) return "polygon(0 0, 100% 0, 100% 100%, 0 100%)";
  const x1 = r.x;
  const y1 = r.y;
  const x2 = r.x + r.w;
  const y2 = r.y + r.h;
  return `polygon(evenodd, 0 0, 100% 0, 100% 100%, 0 100%, 0 0, ${x1}px ${y1}px, ${x1}px ${y2}px, ${x2}px ${y2}px, ${x2}px ${y1}px, ${x1}px ${y1}px)`;
}

/** Spotlight 卡片（挖洞 + ring + 定位; 降级版无 mascot, 标题/正文/进度/按钮） */
export function XlbSpotlight({
  step,
  index,
  total,
  onNext,
  onBack,
  onSkip,
}: {
  step: (typeof XLB_TOUR_STEPS)[number];
  index: number;
  total: number;
  onNext?: () => void;
  onBack?: () => void;
  onSkip: () => void;
}) {
  const [rect, setRect] = useState<Rect | null>(() => measure(step.anchor));
  const [settled, setSettled] = useState(false);

  useLayoutEffect(() => {
    setRect(measure(step.anchor));
    if (!step.anchor) {
      setSettled(true);
      return;
    }
    let frame = 0;
    const update = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => setRect((prev) => measure(step.anchor) ?? prev));
    };
    const el = document.querySelector<HTMLElement>(`[data-tour="${step.anchor}"]`);
    const ro = el && typeof ResizeObserver !== "undefined" ? new ResizeObserver(update) : null;
    if (el) ro?.observe(el);
    window.addEventListener("resize", update);
    window.addEventListener("scroll", update, true);
    // jsdom/测试环境无 matchMedia → 视为开启 reduced-motion（一帧到位, 最安全侧）
    const motion = typeof window.matchMedia === "function" ? window.matchMedia("(prefers-reduced-motion: reduce)").matches : true;
    // reduced-motion: 无过渡一帧到位; 否则下一帧 settle（让 clip-path 过渡生效）
    if (motion) setSettled(true);
    else frame = requestAnimationFrame(() => setSettled(true));
    return () => {
      cancelAnimationFrame(frame);
      ro?.disconnect();
      window.removeEventListener("resize", update);
      window.removeEventListener("scroll", update, true);
    };
  }, [step.anchor]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onSkip();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onSkip]);

  if (step.anchor && !rect) return null;

  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const CARD_W = 320;
  const GAP = 12;
  const cardWidth = Math.min(CARD_W, vw - 24);
  let transform: string;
  if (rect) {
    const left = Math.max(12, Math.min(rect.x, vw - cardWidth - 12));
    const roomBelow = vh - (rect.y + rect.h) - GAP;
    const below = roomBelow >= 150;
    transform = below
      ? `translate3d(${left}px, ${rect.y + rect.h + GAP}px, 0)`
      : `translate3d(${left}px, ${Math.max(12, rect.y - GAP - 160)}px, 0)`;
  } else {
    transform = "translate3d(calc(50vw - 50%), calc(50vh - 50%), 0)";
  }

  return createPortal(
    <div className="pointer-events-none fixed inset-0 z-[60]" aria-live="polite" style={{ fontFamily: "var(--font-sans, ui-sans-serif, system-ui, sans-serif)" }}>
      {/* 遮罩 + 挖洞（reduced-motion 关过渡; 玻璃双兜底同 OMB） */}
      <div
        aria-hidden="true"
        data-xlb-tour-scrim
        style={{
          position: "absolute",
          inset: 0,
          background: "color-mix(in srgb, black 55%, transparent)",
          clipPath: cutout(settled ? rect : null),
          transition: "clip-path .32s cubic-bezier(.22,1,.36,1)",
          transitionProperty: "clip-path",
        }}
      />
      {rect && settled ? (
        <div
          aria-hidden="true"
          data-xlb-tour-ring
          style={{
            position: "absolute",
            left: rect.x,
            top: rect.y,
            width: rect.w,
            height: rect.h,
            borderRadius: 12,
            boxShadow: "0 0 0 2px color-mix(in srgb, var(--color-accent) 85%, transparent), 0 0 30px 4px color-mix(in srgb, var(--color-accent) 30%, transparent)",
          }}
        />
      ) : null}
      <div
        style={{
          position: "absolute",
          left: 0,
          top: 0,
          width: cardWidth,
          transform,
          transition: "transform .32s cubic-bezier(.22,1,.36,1)",
          pointerEvents: "auto",
        }}
      >
        <div
          role="dialog"
          aria-label={step.title}
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 8,
            borderRadius: 16,
            border: "1px solid color-mix(in srgb, var(--color-ink) 10%, transparent)",
            background: "color-mix(in srgb, var(--color-menu) 88%, transparent)",
            backdropFilter: "blur(20px) saturate(150%)",
            WebkitBackdropFilter: "blur(20px) saturate(150%)",
            padding: 14,
            color: "var(--color-ink)",
            boxShadow: "0 24px 60px -20px rgba(0,0,0,.6)",
            opacity: settled ? 1 : 0,
            transition: "opacity .25s ease",
          }}
        >
          <div style={{ fontSize: 13.5, fontWeight: 600, lineHeight: 1.4 }}>{step.title}</div>
          <div style={{ fontSize: 12.5, color: "var(--color-ink-secondary)", lineHeight: 1.55 }}>{step.body}</div>
          <div style={{ display: "flex", alignItems: "center", gap: 10, marginTop: 6 }}>
            <XlbProgressDots total={total} index={index} />
            <div style={{ flex: 1 }} />
            <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)", fontVariantNumeric: "tabular-nums" }}>
              {index + 1}/{total}
            </span>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 2 }}>
            {onBack ? (
              <button
                type="button"
                onClick={onBack}
                style={{ fontSize: 12, color: "var(--color-ink-secondary)", background: "none", border: "none", cursor: "pointer", padding: "4px 6px" }}
              >
                上一步
              </button>
            ) : null}
            {onSkip ? (
              <button
                type="button"
                onClick={onSkip}
                style={{ fontSize: 12, color: "var(--color-ink-tertiary)", background: "none", border: "none", cursor: "pointer", padding: "4px 6px" }}
              >
                跳过
              </button>
            ) : null}
            <div style={{ flex: 1 }} />
            {onNext ? (
              <button
                type="button"
                autoFocus
                onClick={onNext}
                style={{
                  fontSize: 12.5,
                  fontWeight: 600,
                  color: "var(--color-accent-ink)",
                  background: "var(--color-accent)",
                  border: "none",
                  borderRadius: 8,
                  padding: "6px 14px",
                  cursor: "pointer",
                }}
              >
                {index + 1 === total ? "完成" : "下一步"}
              </button>
            ) : null}
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}

/** 步骤状态机：断点存 localStorage, done 后永不再现; 跳过/完成均写 "done" */
export function XlbOnboarding(): ReactNode {
  const [index, setIndex] = useState(() => readState());
  const total = XLB_TOUR_STEPS.length;
  const step = index >= 0 ? XLB_TOUR_STEPS[index] : undefined;

  const finish = useCallback(() => {
    markOnboardingDone();
    setIndex(-1);
  }, []);

  const next = useCallback(() => {
    if (index + 1 >= total) finish();
    else {
      setIndex(index + 1);
      try {
        localStorage.setItem(LS_KEY, String(index + 1));
      } catch {
        /* 静默 */
      }
    }
  }, [index, total, finish]);

  const back = useCallback(() => {
    if (index > 0) setIndex(index - 1);
  }, [index]);

  const shown = useMemo(() => (index >= 0 ? step ? <XlbSpotlight step={step} index={index} total={total} onNext={next} onBack={index > 0 ? back : undefined} onSkip={finish} /> : null : null), [index, total, step, next, back, finish]);

  if (index < 0) return null;
  return shown;
}
