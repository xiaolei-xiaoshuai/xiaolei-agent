/**
 * xlb-new-menu — 壳「＋ 新建」下拉（2026-10-26 任务#24，OMB 侧栏 ＋ 下拉骨架移植）。
 *
 * 骨架（只读快照 @2026-10-26）: ui/omb/src/components/Sidebar.tsx L1688-1772 的
 * 「＋ 新建」下拉（plusOpen + useMenuMotion + div.absolute.z-40.w-52.rounded-xl.
 * border-hairline/50.bg-menu.py-1.5.shadow-2xl + 各项图标/文案/kbd 提示）。
 * OMB 的项是 bot/群组/团队/范本 概念 —— xlb 壳无此概念，项 = 壳真实能力
 * （新会话 / ⌘K 命令面板 / Apps 面板），交互形态与开合运动**原样移植**：
 *   - ＋ 触发钮（批 11: 5199 OMB advanced 顶行钮皮 size-8 rounded-md 透明 + Plus 17;
 *     批 6 曾为 30px 圆 SIMPLE_TOP_BUTTON 皮, 5199 实渲染非 simple 态 → 以实测赢）
 *   - 关闭 200ms 延时卸载（useMenuMotion, OMB components/MenuMotion.tsx）
 *   - reduced-motion 时直接卸载（MenuMotion 内部门控，壳内同款双保险）
 * 不引 OMB 运行时重依赖（主 UI 状态库 / i18n 查表库）——项由调用方以 props 传入。
 */
import { Fragment, type ReactNode } from "react";
import { Plus } from "lucide-react";
import { useMenuMotion } from "../components/MenuMotion";
import { cn } from "@/lib/cn";

export interface XlbPlusMenuItem {
  key: string;
  /** 左侧 15px 图标（调用方传 lucide 元素） */
  icon: ReactNode;
  label: string;
  /** 右侧 kbd 提示（OMB ShortcutHint 同款样式；如 ⌘K） */
  hint?: string;
  /** 2026-10-28 loop 批 15: 本项前画 1px 分隔线（视图组与默认项分组） */
  divider?: boolean;
  /** 2026-10-28 loop 批 15: 项按钮挂 data-tour 锚点（onboarding 引导, 菜单关闭时锚点不可见 → 引导降级居中卡） */
  dataTour?: string;
  onSelect: () => void;
}

/**
 * OMB「＋ 新建」下拉（壳版）：＋ 触发钮（批 11: 5199 OMB advanced 顶行钮皮 size-8 rounded-md 透明）+ w-52 bg-menu 玻璃卡片菜单。
 * open/onOpenChange 由壳自持（壳无 OMB store）；align 控左右贴边。
 * 2026-10-28 loop 批 15: 支持项前分隔线（divider）+ 项/触发钮 data-tour 锚点（onboarding 迁「bot 行 + ＋ 菜单」3 步用）。
 */
export function XlbPlusMenu({
  open,
  items,
  onOpenChange,
  align = "end",
  triggerDataTour,
}: {
  open: boolean;
  items: XlbPlusMenuItem[];
  onOpenChange: (open: boolean) => void;
  align?: "start" | "end";
  /** 2026-10-28 loop 批 15: ＋ 触发钮的 data-tour 锚点（onboarding「＋ 菜单」步） */
  triggerDataTour?: string;
}) {
  const motion = useMenuMotion(open);
  return (
    <div className="relative">
      <button
        type="button"
        aria-label="新建"
        aria-haspopup="menu"
        aria-expanded={open}
        data-tour={triggerDataTour}
        onClick={() => onOpenChange(!open)}
        className={cn(
          // 2026-10-28 loop 批 11: 5199 实渲染 = OMB advanced 顶行钮（Sidebar.tsx L1694-1695:
          // size-8 rounded-md 透明 hover:bg-raised + Plus 17 strokeWidth 2; 旧批 6 SIMPLE_TOP_BUTTON
          // 30px 圆 bg-raised/50 皮撤 —— 5199 非 simple 态，样子以 5199 实测赢）
          "flex size-8 shrink-0 items-center justify-center rounded-md text-ink-secondary transition-colors hover:bg-raised hover:text-ink focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus",
        )}
      >
        <Plus size={17} strokeWidth={2} />
      </button>
      {motion.shown && (
        <div
          role="menu"
          aria-label="新建"
          {...motion.exitProps}
          className={cn(
            "absolute z-40 w-52 rounded-xl border border-hairline/50 bg-menu py-1.5 shadow-2xl",
            motion.className,
            align === "end" ? "top-full right-0 mt-1" : "top-full left-0 mt-1",
          )}
        >
          {items.map((item) => (
            <Fragment key={item.key}>
              {item.divider && <div aria-hidden="true" className="mx-2 my-1 h-px bg-hairline/50" />}
              <button
                type="button"
                role="menuitem"
                data-tour={item.dataTour}
                onClick={() => {
                  item.onSelect();
                  onOpenChange(false);
                }}
                className="flex w-full items-center gap-2.5 px-3 py-2 text-left text-[13.5px] text-ink transition-colors hover:bg-raised/60"
              >
                <span className="shrink-0 text-ink-secondary">{item.icon}</span>
                <span className="min-w-0 flex-1 truncate">{item.label}</span>
                {item.hint && (
                  <kbd
                    aria-hidden="true"
                    className="shrink-0 rounded border border-hairline/50 px-1.5 py-0.5 font-sans text-[11px] leading-none text-ink-secondary"
                  >
                    {item.hint}
                  </kbd>
                )}
              </button>
            </Fragment>
          ))}
        </div>
      )}
    </div>
  );
}
