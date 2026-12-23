/**
 * 2026-10-26 批 5: busy 期"呼吸脸"降级版（OMB TurnPresence 的视觉骨架, 不搬 live-activity/
 * store 依赖）：WorkingDots status-pulse 呼吸 + thinking-shimmer 轮换短语 + since 秒表。
 * shimmer 与 guard 全走 styles.css（L1449 keyframes / L1489+L1491 reduced-motion 静止灰字兜底）。
 */
import { useEffect, useState } from "react";
import { WorkingDots, WorkingTimer } from "../components/WorkingIndicator";

const PHRASES = ["正在思考…", "继续处理中…", "检索线索中…", "整理方案中…"];
const HOLD_MS = 3_200;
const FADE_MS = 320;

export function XlbBusyPresence() {
  // WorkingTimer 按 Date.now() - since（毫秒）算耗时 —— since 必须同为毫秒。
  // 2026-11-24: 旧值 Date.now()/1000（秒）导致差值 ≈1.79e12ms → 显示「29895396m」≈56 年。
  const [startedAt] = useState(() => Date.now());
  const [idx, setIdx] = useState(0);
  const [prevIdx, setPrevIdx] = useState<number | null>(null);

  useEffect(() => {
    const timer = setInterval(() => setIdx((i) => i + 1), HOLD_MS);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    if (idx === 0) return;
    setPrevIdx(idx - 1); // 旧短语进淡出窗口
    const t = setTimeout(() => setPrevIdx(null), FADE_MS);
    return () => clearTimeout(t);
  }, [idx]);

  const cur = PHRASES[idx % PHRASES.length];
  const prev = prevIdx !== null ? PHRASES[prevIdx % PHRASES.length] : null;

  return (
    <div
      data-xlb-busy-presence
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        maxWidth: "var(--chat-bubble-max)",
        alignSelf: "flex-start",
        background: "var(--color-card)",
        color: "var(--color-ink-secondary)",
        borderRadius: 10,
        padding: "8px 14px",
        fontSize: 13,
        lineHeight: 1.55,
        opacity: 0.9,
      }}
    >
      <span style={{ color: "var(--color-accent)", display: "inline-flex" }}>
        <WorkingDots size={3} />
      </span>
      {/* 网格叠层：旧短语淡出 + 新短语 shimmer 入场（与 OMB turn-phrase 同构, 简化为 key 重放） */}
      <span style={{ display: "grid" }}>
        {prev !== null && prev !== cur ? (
          <span
            key={`out:${prevIdx}`}
            aria-hidden="true"
            className="thinking-shimmer animate-shimmer"
            style={{ gridArea: "1/1", color: "var(--color-ink-tertiary)", opacity: 0, transition: `opacity ${FADE_MS}ms ease-in` }}
          >
            {prev}
          </span>
        ) : null}
        <span key={`in:${idx}`} className="thinking-shimmer animate-shimmer" style={{ gridArea: "1/1" }}>
          {cur}
        </span>
      </span>
      <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>
        <WorkingTimer since={startedAt} />
      </span>
    </div>
  );
}
