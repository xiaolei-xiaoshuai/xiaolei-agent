/**
 * SkinPickerPanel — 小雷版主 UI 皮肤选择下拉（任务#4 美学升级, 2026-10-25）。
 * 白嫖 OMB SkinPicker 的 Miniature swatch 语言（data-skin 局部开皮 + tailwind 语义色），
 * 布局改成 2 列网格放进顶栏 dropdown；换肤走 applySkin()（styles.css [data-skin] 全皮即生效）。
 * Miniature 逻辑与 OMB src/components/SkinPicker.tsx 同步（取件不搬 server）。
 */
import { useEffect, useState } from "react";
import { Check, ChevronDown, Palette } from "lucide-react";
import { SKINS, applySkin, readSkin, type SkinId } from "@/lib/skins";
import { cn } from "@/lib/cn";

function Miniature({ skin }: { skin: SkinId }) {
  return (
    <div
      data-skin={skin}
      aria-hidden="true"
      className="flex h-[72px] w-full overflow-hidden rounded-lg bg-app ring-1 ring-hairline/60"
    >
      <div className="flex w-[11px] shrink-0 flex-col items-center gap-[3px] bg-panel pt-[5px]">
        <span className="size-[5px] rounded-full bg-accent" />
        <span className="size-[5px] rounded-full bg-ink-secondary/40" />
        <span className="size-[5px] rounded-full bg-ink-secondary/40" />
      </div>
      <div className="flex w-[30px] shrink-0 flex-col gap-[3px] border-r border-hairline bg-panel p-[4px]">
        <span className="flex h-[9px] w-full items-center gap-[2px] rounded-sm bg-raised px-[2px]">
          <span className="size-[4px] shrink-0 rounded-full bg-accent" />
          <span className="h-[2px] flex-1 rounded-full bg-ink/50" />
        </span>
        <span className="h-[3px] w-[80%] rounded-full bg-ink-secondary/30" />
        <span className="h-[3px] w-[62%] rounded-full bg-ink-secondary/30" />
        <span className="h-[3px] w-[74%] rounded-full bg-ink-secondary/30" />
      </div>
      <div className="flex min-w-0 flex-1 flex-col gap-[4px] p-[6px]">
        <span className="h-[13px] w-[62%] self-end rounded-md bg-bubble-user" />
        <div className="flex w-[88%] flex-col gap-[3px] rounded-md bg-card p-[4px]">
          <span className="h-[2px] w-full rounded-full bg-ink/45" />
          <span className="h-[2px] w-[85%] rounded-full bg-ink/45" />
          <span className="h-[2px] w-[60%] rounded-full bg-ink-secondary/40" />
        </div>
        <div className="mt-auto flex items-center gap-[4px]">
          <span className="h-[11px] flex-1 rounded-full bg-inset ring-1 ring-hairline" />
          <span className="flex size-[11px] items-center justify-center rounded-full bg-accent">
            <span
              className="h-[1.5px] w-[5px] rounded-full"
              style={{ background: "var(--color-accent-ink)" }}
            />
          </span>
        </div>
      </div>
    </div>
  );
}

export function SkinPickerPanel() {
  // OMB 同款：main.tsx 首帧前写 document data-skin，readSkin() 兜底
  const [active, setActive] = useState<SkinId>(() => (document.documentElement.dataset.skin as SkinId) || readSkin());
  const current = SKINS.find((s) => s.id === active) ?? SKINS[SKINS.length - 1];
  const [open, setOpen] = useState(false);

  // 2026-10-27 loop 批 4: Esc 关（dialog 惯例, 对齐 xlb-apps-panel 的全局 keydown 写法;
  //   OMB 原版 SkinPicker 无 Esc, 壳自持开关补上; 关闭时不监听, 不误伤聊天框的 Esc 清输入）
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        title="切换皮肤（9 套）"
        className={cn(
          "flex cursor-pointer items-center gap-1.5 rounded-md border px-2 py-[3px] text-[12px] transition-colors",
          open
            ? "border-accent-border bg-control text-ink"
            : "border-hairline bg-inset text-ink-secondary hover:border-hairline hover:text-ink",
        )}
      >
        <Palette size={13} className="shrink-0" />
        <span>{current.name}</span>
        <ChevronDown size={12} className={cn("transition-transform", open && "rotate-180")} />
      </button>
      {open && (
        <>
          {/* 透明拦截层：点外面即收起（比 document listener 轻, 不干扰键盘） */}
          <div className="fixed inset-0 z-40" onClick={() => setOpen(false)} aria-hidden="true" />
          {/* 2026-10-26 批 4: 浮层玻璃化 —— glass-surface（styles.css L1029, color-mix 派生自皮肤 token,
              9 皮肤零额外改动; 自带 border/shadow, 撤掉 bg-panel/shadow-lg; 双兜底 L1082/L1095） */}
          <div className="animate-pop-in glass-surface absolute right-0 top-full z-50 mt-2 w-[356px] rounded-xl p-3">
            <div className="grid grid-cols-2 gap-2.5">
              {SKINS.map((skin) => {
                const selected = skin.id === active;
                return (
                  <button
                    key={skin.id}
                    type="button"
                    onClick={() => {
                      applySkin(skin.id);
                      setActive(skin.id);
                      setOpen(false);
                    }}
                    aria-pressed={selected}
                    className={cn(
                      "flex cursor-pointer flex-col gap-1.5 rounded-lg border p-1.5 text-left transition-colors",
                      selected
                        ? "border-accent-border bg-control"
                        : "border-hairline/60 hover:border-hairline hover:bg-control/50",
                    )}
                  >
                    <Miniature skin={skin.id} />
                    <div className="flex items-start gap-1 px-0.5 pb-0.5">
                      <div className="min-w-0 flex-1">
                        <div className="text-[12px] font-medium text-ink">{skin.name}</div>
                        <div className="mt-0.5 text-[10.5px] leading-snug text-ink-secondary">{skin.tagline}</div>
                      </div>
                      {selected && <Check size={12} className="mt-0.5 shrink-0 text-accent-text" />}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
