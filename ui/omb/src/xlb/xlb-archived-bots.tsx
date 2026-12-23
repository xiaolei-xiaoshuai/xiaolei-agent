/**
 * xlb-archived-bots — 已归档机器人行（2026-11-25 用户拍板「删除不丢数据」的恢复面）。
 *
 * 背景：「删 bot」改成归档（壳 archiveBot）——档案移进 localStorage xlb-archived-bots-v1,
 *   名下会话回落小雷桶（sessionBotMap 不清 → 恢复后 sessionsForBot 按 aliveBotIds 自动回挂,
 *   会话本体在后端 ui_sessions.json/ledger, 全程零损失）。本组件 = 归档行的恢复/彻底删除面。
 *
 * 入口演变（2026-11-25 同日两版）：
 *   ① 首版 = ＋ 菜单「已归档机器人 (N)」开 modal 皮（OMB ArchivedBotsPanel 抄）;
 *   ② 用户现场「操作不明显, 跟隐藏会话不一样」→ 入口收拢侧栏：bot 行 hover ⋯ 菜单「归档机器人」
 *      + 侧栏常驻「已归档机器人 (N)」区（已隐藏会话区同款可折叠皮, N=0 整区不显）;
 *      本文件撤 modal, 行提为 XlbArchivedBotRow 挂进侧栏区（行内「恢复」+「彻底删除」两步 arming）。
 *
 * 皮源：OMB ui/omb/src/components/ArchivedBotsPanel.tsx（行 = 名称 + 归档时刻 + 恢复钮 + 删除钮;
 *   彻底删除用 GroupView armDel 同款两步 arming 3s 防误点）。
 *
 * 数据面（壳自持, 零后端）: onRestore/onRemove 走壳 restoreArchivedBot / removeArchivedBot
 *   （写回/删 xlb-archived-bots-v1, 行自身不落盘）。
 */
import { useEffect, useRef, useState } from "react";
import { Archive, Trash2 } from "lucide-react";
import type { ArchivedBotEntry } from "./xlb-bot-profiles";

export function archivedAtLabel(ts: number): string {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/** 侧栏归档行（窄皮, 口径同已隐藏会话行 12px/11px）：色点 + 名称/归档时刻 + 恢复钮 + 彻底删除钮（两步 arming 3s） */
export function XlbArchivedBotRow({
  entry,
  onRestore,
  onRemove,
}: {
  entry: ArchivedBotEntry;
  onRestore: () => void;
  onRemove: () => void;
}) {
  const [arming, setArming] = useState(false);
  const timer = useRef<number | null>(null);
  useEffect(() => () => {
    if (timer.current !== null) window.clearTimeout(timer.current);
  }, []);
  const pickRemove = () => {
    if (!arming) {
      setArming(true);
      timer.current = window.setTimeout(() => setArming(false), 3000);
      return;
    }
    if (timer.current !== null) window.clearTimeout(timer.current);
    setArming(false);
    onRemove();
  };
  const { profile } = entry;
  return (
    <div className="mt-1 flex items-center gap-2 rounded-lg px-1.5 py-1" data-xlb-archived-bot-row={profile.id}>
      {/* 色点 = bot hue（恢复后侧栏头像同款渐变的首色） */}
      <span
        aria-hidden="true"
        className="size-3 shrink-0 rounded-full"
        style={{ background: `hsl(${profile.hue} 70% 55%)` }}
      />
      <div className="min-w-0 flex-1">
        <div className="truncate text-[12px] font-medium text-ink">{profile.name}</div>
        <div className="text-[10px] tabular-nums text-ink-tertiary">归档于 {archivedAtLabel(entry.archivedAt)}</div>
      </div>
      <button
        type="button"
        data-xlb-archived-restore={profile.id}
        onClick={onRestore}
        title="恢复该机器人（档案写回侧栏; 名下会话自动挂回）"
        className="shrink-0 rounded-md border border-hairline/60 bg-raised/50 px-2 py-0.5 text-[11px] text-ink transition-colors hover:bg-raised"
        style={{ cursor: "pointer" }}
      >
        <span className="inline-flex items-center gap-1">
          <Archive size={12} aria-hidden="true" />
          恢复
        </span>
      </button>
      <button
        type="button"
        data-xlb-archived-remove={profile.id}
        onClick={pickRemove}
        title={arming ? "再点一次确认彻底删除档案（会话本体在后端, 不受影响）" : "彻底删除该档案（仅丢档案, 会话本体保留）"}
        className={
          "shrink-0 rounded-md border px-2 py-0.5 text-[11px] transition-colors " +
          (arming
            ? "border-danger/50 bg-danger/10 text-danger"
            : "border-hairline/60 bg-transparent text-ink-tertiary hover:bg-raised")
        }
        style={{ cursor: "pointer" }}
      >
        <span className="inline-flex items-center gap-1">
          <Trash2 size={11} aria-hidden="true" />
          {arming ? "再点确认删除" : "彻底删除"}
        </span>
      </button>
    </div>
  );
}
