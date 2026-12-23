/**
 * XlbDayDivider — 聊天列跨天日期分隔线（"10月26日周二 09:45"）。
 *
 * OMB 的 NewMessagesDivider 依赖 @/lib/unread-divider + i18n 全链路 → 不整拷,
 * 按 OMB token 语言自绘日期分隔（py-3 text-center text-[13px] text-ink-secondary）。
 * 2026-10-27 loop 批 8: 文案对齐 5199 实 DOM（居中分隔线 = "10月24日周六 16:45", 日期+时间）,
 * 时间取当天首条消息 ts。
 * XlbMessage.ts 可选（旧快照无 ts）→ 调用方仅在 ts 在位时渲染。
 */
import { cn } from "@/lib/cn";

const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];

/** 同日判定键（本地日历日 YYYY-MM-DD; ts = unix 秒） */
export function dayKey(ts: number): string {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
}

/** 分隔文案（批 8: "10月26日周二 09:45" — OMB 居中分隔线同款 日期+时间） */
export function dayLabel(ts: number): string {
  const d = new Date(ts * 1000);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${d.getMonth() + 1}月${d.getDate()}日周${WEEKDAYS[d.getDay()]} ${hh}:${mm}`;
}

export function XlbDayDivider({ ts, className }: { ts: number; className?: string }) {
  return (
    <div
      role="separator"
      className={cn("py-3 text-center text-[13px] text-ink-secondary select-none", className)}
    >
      {dayLabel(ts)}
    </div>
  );
}
