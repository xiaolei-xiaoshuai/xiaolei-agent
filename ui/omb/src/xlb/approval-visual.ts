// ui/omb/src/xlb/approval-visual.ts
/**
 * 审批卡视觉常量（2026-10-26 OMB 移植批 2）。
 *
 * 视觉骨架取自 src/components/ApprovalCard.tsx @2026-10-26 快照（522 行,
 * 逻辑耦合 state store/i18n 不搬, 只取"皮"）：
 *   - pending 卡：accent 半透明描边（OMB border-accent/40）
 *   - settled 卡：hairline/30 描边 + 70% 不透明 + 单行降级（收起按钮）
 *   - 告警盒：warning 色 30% 边 + 10% 底（OMB text-warning 语义）
 *   - 图标：pending = ShieldCheck(text-accent) / allow = Check(text-success)
 *
 * xlb 壳不走 Tailwind 类（样式 = inline + var(--color-*) 皮肤 token），
 * 所以 OMB 的 /40 /10 色度语法一律转成 color-mix(in srgb, var(--color-*) N%, transparent)
 * 在**渲染期**由浏览器解析（9 皮肤零改动, token 换皮色值自动跟）。
 * 入场动画挂 OMB 现成工具类 animate-panel-in（styles.css @theme --animate-panel-in,
 * reduced-motion 双守卫 L1488/L1509 已覆盖, 不新造 keyframe）。
 */

/** OMB border-accent/40 —— pending 描边 */
export const APPROVAL_PENDING_BORDER = "color-mix(in srgb, var(--color-accent) 40%, transparent)";
/** OMB border-hairline/30 —— settled 描边 */
export const APPROVAL_SETTLED_BORDER = "color-mix(in srgb, var(--color-hairline) 30%, transparent)";
/** OMB border-warning/30 + bg-warning/10 —— 风险告警盒 */
export const APPROVAL_WARN_BORDER = "color-mix(in srgb, var(--color-warning) 30%, transparent)";
export const APPROVAL_WARN_BG = "color-mix(in srgb, var(--color-warning) 10%, transparent)";
/** settled 卡不透明降级（OMB opacity-70） */
export const APPROVAL_SETTLED_OPACITY = 0.7;

/** 风险分级：risk_digest 里出现"危险/高"→ danger 描边, 其余一律 warning（轻引擎默认档）。
 *  纯 UI 分级, 后端 risk_digest 文案语义不动。 */
export type ApprovalRiskTier = "high" | "default";

export function approvalRiskTier(riskDigest: string): ApprovalRiskTier {
  const s = riskDigest || "";
  return /危险|高危|不可逆|risky|destructive/i.test(s) ? "high" : "default";
}

/** 待决 = accent 40% 描边; 高危分级 = danger 50% 描边（比 OMB 单档 accent 多一分紧迫感, 色值仍走皮肤 token） */
export function approvalCardBorder(tier: ApprovalRiskTier): string {
  return tier === "high"
    ? "color-mix(in srgb, var(--color-danger) 50%, transparent)"
    : APPROVAL_PENDING_BORDER;
}
