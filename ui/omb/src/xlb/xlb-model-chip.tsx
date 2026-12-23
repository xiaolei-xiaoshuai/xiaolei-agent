// ui/omb/src/xlb/xlb-model-chip.tsx
/**
 * 2026-10-27 loop 批 5: 顶栏 OMB 模型 chip（5199 主列 chathead 右槽模型按钮）。
 * 皮 = OMB ModelPicker.tsx L788-816 模型钮（rounded-full border-hairline/40 bg-control/60
 *   py-1 pl-2 pr-2.5 text-[13px] hover:bg-raised-hover + max-w-[160px] truncate + ChevronDown
 *   rotate-180）; OMB 的 provider 品牌标记 xlb 无资产 → lucide Sparkles 顶皮（皮换件, 语义不变）。
 * 行为: OMB ModelPicker L771 `if (bot.busy) return;`（运行中锁钮, title model.busy）→ 壳
 *   传 busy 同款锁; 壳模型是会话级（XlbSessionPatchReq.model）→ 无会话时不可开。
 * 下拉 = 壳轻拦截层惯例（SkinPicker/apps-panel 系: fixed inset-0 z-40 + glass-surface + Esc
 *   关）: ① 自由输入行（旧顶栏 .xlb-pill-input 功能迁入, 仅 Enter 提交——旧 blur 提交在嵌套
 *   下拉里语义模糊, 有意迁移并注）; ② 可用 provider 行（点行 → onCommit(default_model) +
 *   Check 标记当前值）。数据走 props（壳取数）, 组件不碰 api → 可单测。
 */
import { useEffect, useState } from "react";
import { Check, ChevronDown, Sparkles } from "lucide-react";
import type { XlbProviderRow } from "./xlb-api";

export function XlbModelChip({
  model,
  providers,
  busy,
  hasSession,
  onCommit,
}: {
  model: string;
  providers: XlbProviderRow[];
  busy: boolean;
  hasSession: boolean;
  onCommit: (model: string) => void;
}) {
  const [open, setOpen] = useState(false);
  // 每次重开 → 草稿复位到当前值（防旧草稿残留）
  const [draft, setDraft] = useState(model);
  useEffect(() => {
    if (open) setDraft(model);
  }, [open, model]);

  // Esc 关（dialog 惯例, 对齐 xlb-apps-panel 全局 keydown 写法; 面板关时不挂监听）
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  const avail = providers.filter((p) => p.available && p.default_model);
  const locked = busy || !hasSession;
  const title = busy
    ? "运行中不可切换模型"
    : !hasSession
      ? "先打开会话再切换模型"
      : "当前模型（点击切换 / 自定义）";

  return (
    <div className="relative">
      {/* OMB ModelPicker.tsx L788-816 模型钮皮（provider mark 位 → Sparkles） */}
      <button
        type="button"
        onClick={() => {
          if (locked) return; // OMB L771: busy 不展开
          setOpen((v) => !v);
        }}
        aria-expanded={open && !locked}
        aria-haspopup="dialog"
        title={title}
        className="flex items-center gap-1.5 rounded-full border border-hairline/40 bg-control/60 py-1 pl-2 pr-2.5 text-[13px] text-ink hover:bg-raised-hover disabled:cursor-not-allowed disabled:opacity-50"
      >
        <Sparkles size={14} className="shrink-0 text-ink-secondary" aria-hidden="true" />
        <span className="flex min-w-0 items-center gap-1">
          <span className="max-w-[160px] truncate">{model.trim() || "default"}</span>
        </span>
        <ChevronDown
          size={14}
          className={`shrink-0 text-ink-secondary transition-transform ${open ? "rotate-180" : ""}`}
          aria-hidden="true"
        />
      </button>
      {open && (
        <>
          {/* 透明拦截层：点外面即收起（比 document listener 轻, 壳 SkinPicker 同款） */}
          <div className="fixed inset-0 z-40" onClick={() => setOpen(false)} aria-hidden="true" />
          <div className="animate-pop-in glass-surface absolute right-0 top-full z-50 mt-1 w-64 rounded-xl p-2">
            {/* 自由输入行（旧顶栏 .xlb-pill-input 功能; Enter 提交, 空串 = 回默认模型） */}
            <input
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  const v = draft.trim();
                  if (v !== model.trim()) onCommit(v);
                  setOpen(false);
                }
              }}
              placeholder="自定义模型 / 路由关键字（空 = 默认）"
              className="xlb-pill-input w-full"
              style={{
                fontSize: 12,
                color: "var(--color-ink)",
                background: "var(--color-inset)",
                border: "1px solid var(--color-hairline)",
                borderRadius: 999,
                padding: "4px 14px",
                outline: "none",
              }}
            />
            {avail.length > 0 && (
              <div className="mt-2 border-t border-hairline/25 pt-1.5">
                <div className="px-2 text-[11px] font-medium text-ink-secondary">可用 provider</div>
                {avail.map((p) => (
                  <button
                    key={p.name}
                    type="button"
                    onClick={() => {
                      onCommit(p.default_model);
                      setOpen(false);
                    }}
                    title={`切换到 ${p.display_name || p.name}`}
                    className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-raised-hover"
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[12px] font-medium text-ink">
                        {p.display_name || p.name}
                      </span>
                      <span className="block truncate font-mono text-[11px] text-ink-secondary">
                        {p.default_model}
                      </span>
                    </span>
                    {model.trim() === p.default_model && (
                      <Check size={13} className="shrink-0 text-accent-text" aria-hidden="true" />
                    )}
                  </button>
                ))}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
