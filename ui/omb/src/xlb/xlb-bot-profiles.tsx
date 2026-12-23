/**
 * xlb-bot-profiles — 壳侧 bot 档案体系（2026-10-29 loop 批 16 · 方案 A，用户拍板）。
 *
 * 背景：批 14/15 把「BOT（多 bot 体系）先不做」读成 bot 相关全不动，侧栏做成了
 * 写死小雷的静态单行，27 条对话假挂小雷（无 bot 归属概念）。批 16 补齐
 * OMB 5199 参照模型的「bot 列表 + 可创建 + 对话按 bot 归属」面：
 *   - 方案 A = **纯 UI 层**：档案存 localStorage（后端零改动）；
 *   - 方案 B（bot 档案进 8001、执行层按 bot 装配系统提示词/权限）记案留后 ——
 *     档案里系统提示词/权限倾向是「档案」，执行层不读，UI 处如实灰注。
 *
 * 皮源（只读快照）: ui/omb/src/components/NewBotDialog.tsx L42-70
 *   CompanionNewBotDialog（简化创建卡皮: fixed inset-0 z-50 bg-black/50 遮层 +
 *   max-w-sm rounded-2xl border-hairline/50 bg-panel p-5 内卡 + 取消 rounded-lg px-3 py-2 /
 *   创建 rounded-lg bg-accent px-4 py-2 text-white）——壳 XlbNewBotDialog 同款。
 *
 * 数据面（壳自持, localStorage 双键）:
 *   - xlb-bots-v1       user bot 档案数组（内置小雷 XLB_BUILTIN_BOT 不在其中）
 *   - xlb-session-bot-v1  Record<sessionId, botId> —— 会话→bot 归属 mapping。
 *     内置小雷桶 = 未打标的会话 + 指向「已删 bot id」的残留映射（sessionsForBot 回落,
 *     不伪造归属）；旧会话（建档前的 27 条）全部天然归小雷桶。
 *
 * 头像：内置与 user bot 均统一为数字人图片（BOT_AVATAR_IMAGES，未传则降级第一张；
 *   内置小雷默认 /mascot-main.png），移除旧 cursor 箭头形 + hue 渐变头像系统。
 */
import { useEffect, useState } from "react";
import { type XlbMausMode } from "./xlb-mascot";
import type { XlbProviderRow } from "./xlb-api";
import type { XlbSession } from "../../../xiaolei-protocol/protocol";

/** 权限倾向（档案字段; 2026-12-10 第 4 部分起后端档案家同名字段, 执行层映射为 P1） */
export type XlbBotPermission = "ask-first" | "decide" | "full";

/** 壳侧 bot 档案（localStorage 镜像; 2026-12-10 第 4 部分 P0 起与后端档案家 /api/bots 双写,
 *  后端 state_dir()/bots/<id>.json 为执行层读取源） */
export interface XlbBotProfile {
  id: string;
  name: string;
  /** 头像色 hue（0-359; 内置小雷为 mascot, hue 仅备查） */
  hue: number;
  /** 头像图片 URL（数字人图，如 /mascot-main.png; 未传则降级 BOT_AVATAR_IMAGES[0].src） */
  avatar?: string;
  /** 档案人设（= 后端档案 soul; 2026-12-10 起执行层注入回合, 上限 2000 字） */
  systemPrompt?: string;
  /** 模型绑定: 该 bot 名下会话 model 空时缺省继承（新会话 /patch 落库, 批 16 生效） */
  model?: string;
  /** 权限倾向（档案字段; 后端同名字段, 执行层映射 P1） */
  permission?: XlbBotPermission;
  /** 长期记忆（MEMORY.md 语义: 与系统提示词成对, 执行层注入上限 3000 字; 后端 <id>.memory.md） */
  memory?: string;
  /** 云电脑面（2026-12-10 用户拍板「这个 bot 云连接的是哪部分云电脑」）:
 *  local=本机 / cloud=云电脑（看 cloudBackend + machine）; 缺省 local */
  computer?: "local" | "cloud" | string;
  /** cloud 时的后端: box / vps */
  cloudBackend?: string;
  /** 机器标签（本机=主机名; 云=机器名/ID） */
  machine?: string;
  /** 档案已同步到后端 /api/bots（false/缺省 = 仅壳侧 localStorage, UI 注「档案未同步」） */
  synced?: boolean;
  builtin: boolean;
  createdAt: number;
}

/** 权限倾向壳值 → 后端档案值（ask-first=先问我 / decide=它定 / full=全权） */
export const PERM_TO_BACKEND: Record<XlbBotPermission, string> = {
  "ask-first": "ask",
  decide: "auto",
  full: "full",
};

/** 壳侧档案 → 后端 PATCH 载荷映射（XlbBotPatchReq 形状; null 语义: mcpServers null=全部） */
export function botArchiveSyncPayload(p: XlbBotProfile): import("./xlb-api").XlbBotPatchReq {
  return {
    name: p.name,
    hue: String(p.hue),
    avatar: p.avatar,
    soul: p.systemPrompt,
    model: p.model,
    permission: p.permission ? PERM_TO_BACKEND[p.permission] : undefined,
  };
}

/** 内置小雷（壳身份, 不可删; 名字锁, 档案面只读） */
export const XLB_BUILTIN_BOT: XlbBotProfile = {
  id: "xlb",
  name: "小雷",
  hue: 145,
  avatar: "/mascot-main.png",
  builtin: true,
  createdAt: 0,
};

export const BOTS_LS_KEY = "xlb-bots-v1";
export const SESSION_BOT_LS_KEY = "xlb-session-bot-v1";
/** 2026-11-25: 归档 bot 档案（"删除"=移进归档, 档案保留可恢复; 后端零改动, 纯壳侧） */
export const ARCHIVED_BOTS_LS_KEY = "xlb-archived-bots-v1";

/** 归档条目: 完整 bot 档案 + 归档时刻（unix 秒, 面板显「归档于 MM-DD」） */
export interface ArchivedBotEntry {
  profile: XlbBotProfile;
  archivedAt: number;
}

/** 8 色头像 swatch（内置绿默认, OMB Ziggy 蓝档 210 在列） */
export const BOT_HUE_CHOICES: Array<{ label: string; hue: number }> = [
  { label: "绿", hue: 145 },
  { label: "蓝", hue: 210 },
  { label: "紫", hue: 262 },
  { label: "红", hue: 340 },
  { label: "橙", hue: 28 },
  { label: "黄", hue: 45 },
  { label: "青", hue: 190 },
  { label: "粉", hue: 320 },
];

/** 数字人头像图（新建/编辑机器人选头像; tracked 优先避免缺资源，其余 svg 为可选）
 *  2026-12-10: 追加 4 个 Agnes img2img 变体（同脸不同姿态/配色, 基于 mascot-main 参考图;
 *  资产在 ui/omb/public/mascot-{code,doc,lab,fun}.svg + 512px .png）。
 *  既有 5 槽顺序不动 — 旧档案里存的 src 字符串要能继续命中。 */
export const BOT_AVATAR_IMAGES: Array<{ label: string; src: string }> = [
  { label: "数字人主图", src: "/mascot-main.png" },
  { label: "数字人-2", src: "/mascot-2.svg" },
  { label: "数字人-3", src: "/mascot-3.svg" },
  { label: "数字人-4", src: "/mascot-4.svg" },
  { label: "数字人-ok", src: "/mascot-ok.svg" },
  { label: "编码", src: "/mascot-code.svg" },
  { label: "书写", src: "/mascot-doc.svg" },
  { label: "实验", src: "/mascot-lab.svg" },
  { label: "玩伴", src: "/mascot-fun.svg" },
];

export const XLB_BOT_PERMISSIONS: Array<{ value: XlbBotPermission; label: string }> = [
  { value: "ask-first", label: "先问我" },
  { value: "decide", label: "它定" },
  { value: "full", label: "全权" },
];

/** hue 归一 0-359 */
export function hueStops(hue: number): [string, string, string] {
  const h = ((Math.round(hue) % 360) + 360) % 360;
  return [`hsl(${h} 70% 80%)`, `hsl(${h} 60% 55%)`, `hsl(${h} 70% 35%)`];
}

/** hue → OMB 同款三阶渐变（80% → 55% → 35%, OMB mascot 渐变 shell 对应物） */
export function botAvatarGradient(hue: number): string {
  const [a, b, c] = hueStops(hue);
  return `linear-gradient(135deg, ${a} 0%, ${b} 55%, ${c} 100%)`;
}

// ── localStorage store（损坏/缺席 → 空档, 不抛） ──────────────────────────

export function loadUserBots(): XlbBotProfile[] {
  try {
    const raw = localStorage.getItem(BOTS_LS_KEY);
    if (!raw) return [];
    const arr = JSON.parse(raw);
    if (!Array.isArray(arr)) return [];
    return arr.filter(
      (b): b is XlbBotProfile =>
        b !== null && typeof b === "object" && typeof (b as XlbBotProfile).id === "string" && !b.builtin,
    );
  } catch {
    return [];
  }
}

export function saveUserBots(bots: XlbBotProfile[]): void {
  try {
    localStorage.setItem(BOTS_LS_KEY, JSON.stringify(bots));
  } catch {
    /* 隐私模式等 localStorage 不可用 → 静默降级（内存态仍有效） */
  }
}

/** 2026-11-25: 归档 bot 存取（同 loadUserBots 容错口径: 坏档 → [], 不崩; 拒 builtin 条目） */
export function loadArchivedBots(): ArchivedBotEntry[] {
  try {
    const raw = localStorage.getItem(ARCHIVED_BOTS_LS_KEY);
    if (!raw) return [];
    const arr = JSON.parse(raw);
    if (!Array.isArray(arr)) return [];
    return arr.filter(
      (e): e is ArchivedBotEntry =>
        e !== null &&
        typeof e === "object" &&
        typeof (e as ArchivedBotEntry).archivedAt === "number" &&
        (e as ArchivedBotEntry).profile !== null &&
        typeof (e as ArchivedBotEntry).profile === "object" &&
        typeof (e as ArchivedBotEntry).profile.id === "string" &&
        !(e as ArchivedBotEntry).profile.builtin,
    );
  } catch {
    return [];
  }
}

export function saveArchivedBots(entries: ArchivedBotEntry[]): void {
  try {
    localStorage.setItem(ARCHIVED_BOTS_LS_KEY, JSON.stringify(entries));
  } catch {
    /* 同上, 静默降级 */
  }
}

export function loadSessionBotMap(): Record<string, string> {
  try {
    const raw = localStorage.getItem(SESSION_BOT_LS_KEY);
    if (!raw) return {};
    const obj = JSON.parse(raw);
    return obj && typeof obj === "object" && !Array.isArray(obj) ? (obj as Record<string, string>) : {};
  } catch {
    return {};
  }
}

export function saveSessionBotMap(map: Record<string, string>): void {
  try {
    localStorage.setItem(SESSION_BOT_LS_KEY, JSON.stringify(map));
  } catch {
    /* 同上, 静默降级 */
  }
}

/** 建 bot（id 时间戳+随机段, 防同毫秒撞车; 2026-12-10 起带 memory/云电脑面, synced 由壳 createBot 定） */
export function createBotProfile(
  input: XlbNewBotInput,
  now: number = Date.now(),
): XlbBotProfile {
  const id = `bot_${now.toString(36)}_${Math.floor(Math.random() * 46656).toString(36)}`;
  return {
    id,
    name: input.name.trim(),
    hue: input.hue,
    avatar: input.avatar ?? BOT_AVATAR_IMAGES[0].src,
    systemPrompt: input.systemPrompt?.trim() || undefined,
    model: input.model?.trim() || undefined,
    permission: input.permission ?? "ask-first",
    memory: input.memory?.trim() || undefined,
    computer: input.computer ?? "local",
    cloudBackend: input.cloudBackend?.trim() || undefined,
    machine: input.machine?.trim() || undefined,
    builtin: false,
    createdAt: now,
  };
}

/**
 * 按 bot 归属切会话（纯函数, 守卫可测）：
 * - user bot：只有 map 打标到它的会话；
 * - 内置小雷（botId === XLB_BUILTIN_BOT.id）：未打标会话 + 打标内置 +
 *   指向「已删 bot」（不在 aliveIds）的残留映射 → 全回落内置桶（不伪造归属）。
 */
export function sessionsForBot(
  sessions: XlbSession[],
  map: Record<string, string>,
  botId: string,
  aliveIds: string[],
): XlbSession[] {
  if (botId === XLB_BUILTIN_BOT.id) {
    return sessions.filter((s) => {
      const owner = map[s.id];
      return owner === undefined || owner === XLB_BUILTIN_BOT.id || !aliveIds.includes(owner);
    });
  }
  return sessions.filter((s) => map[s.id] === botId);
}

/** 会话打标（返回新 map, 不 mutate）；内置桶 = 不写 key（归属缺省即小雷） */
export function tagSessionForBot(map: Record<string, string>, sessionId: string, botId: string): Record<string, string> {
  const next = { ...map };
  if (botId === XLB_BUILTIN_BOT.id) delete next[sessionId];
  else next[sessionId] = botId;
  return next;
}

/**
 * 2026-11-25: 可见会话（纯函数, 守卫可测）——镜像 OMB visibleSidebarThreads 的
 * 「隐藏不显, 但 active 例外」规则（ui/omb/src/components/SidebarThreadRow.tsx:138-152）:
 * 被隐藏（hidden=true）的会话从侧栏列表滤掉, 唯独当前正在看的 active 会话保留
 * （隐藏了正在跑的会话它不突然消失, 带「已隐藏」副标）。
 * 过滤只做前端壳: GET /api/sessions 仍返回全部会话, 非 UI 消费者契约不变。
 */
export function visibleSessions(list: XlbSession[], activeId: string | null): XlbSession[] {
  return list.filter((s) => !s.hidden || (activeId !== null && s.id === activeId));
}

/** bot 头像：内置与 user bot 均统一为数字人图片（profile.avatar，未传则降级 BOT_AVATAR_IMAGES[0].src） */
export function XlbBotAvatar({
  profile,
  size = 36,
  className,
  /** 保留 prop 兼容现有调用点（对头像不再生效；内置与 user bot 同图渲染） */
  mode: _mode = "idle",
}: {
  profile: XlbBotProfile;
  size?: number;
  mode?: XlbMausMode;
  className?: string;
}) {
  return (
    <img
      src={profile.avatar || BOT_AVATAR_IMAGES[0].src}
      alt={profile.name}
      style={{ width: size, height: size, objectFit: "cover", display: "block", flexShrink: 0 }}
      className={className}
    />
  );
}

// ── 新建机器人对话框（OMB CompanionNewBotDialog L42-70 简化卡皮） ─────────

/** 创建入参（对话框 → 壳 createBotProfile 落 localStorage + /api/bots 同步; 2026-12-10 第 4 部分） */
export interface XlbNewBotInput {
  name: string;
  hue: number;
  avatar?: string;
  systemPrompt?: string;
  model?: string;
  permission?: XlbBotPermission;
  memory?: string;
  computer?: string;
  cloudBackend?: string;
  machine?: string;
}

/** 档案云电脑面展示值（执行环境行）：本机 / 云电脑·box·机器名（如实, 档案记载） */
export function computerLabel(p: Pick<XlbBotProfile, "computer" | "cloudBackend" | "machine">): string {
  const c = p.computer || "local";
  if (c === "local") return p.machine ? `本机 · ${p.machine}` : "本机";
  return ["云电脑", p.cloudBackend, p.machine].filter(Boolean).join(" · ");
}

/**
 * 新建机器人对话框（壳 XlbNewBotDialog）：OMB CompanionNewBotDialog 皮 ——
 * fixed 遮层 + max-w-sm 内卡（rounded-2xl border-hairline/50 bg-panel p-5）；
 * 字段 = 名字 / 8 色 hue swatch / 系统提示词（档案灰注）/ 模型绑定（真 /patch）/ 权限倾向（档案灰注）；
 * Esc / 点遮层 / 取消关, 名字空时「创建」置灰。数据全走 props（onCreate 回壳写 store）, 组件不碰 localStorage。
 */
export function XlbNewBotDialog({
  open,
  providers,
  onClose,
  onCreate,
}: {
  open: boolean;
  providers: XlbProviderRow[];
  onClose: () => void;
  onCreate: (input: XlbNewBotInput) => void;
}) {
  const [name, setName] = useState("");
  const [hue, setHue] = useState(145);
  const [avatar, setAvatar] = useState(BOT_AVATAR_IMAGES[0].src);
  const [prompt, setPrompt] = useState("");
  const [model, setModel] = useState("");
  const [permission, setPermission] = useState<XlbBotPermission>("ask-first");
  // 2026-12-10 第 4 部分: 执行环境（云电脑）—— 用户拍板「这个 bot 云连接的是哪部分云电脑」
  const [computer, setComputer] = useState<"local" | "cloud">("local");
  const [cloudBackend, setCloudBackend] = useState("");
  const [machine, setMachine] = useState("");

  // 每次重开 → 草稿复位（防旧草稿残留, 同 XlbModelChip 口径）
  useEffect(() => {
    if (open) {
      setName("");
      setHue(145);
      setAvatar(BOT_AVATAR_IMAGES[0].src);
      setPrompt("");
      setModel("");
      setPermission("ask-first");
      setComputer("local");
      setCloudBackend("");
      setMachine("");
    }
  }, [open]);

  // Esc 关（dialog 惯例; 开时才挂监听）
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const avail = providers.filter((p) => p.available && p.default_model);
  const nameOk = name.trim().length > 0;
  const submit = () => {
    if (!nameOk) return;
    onCreate({
      name: name.trim(),
      hue,
      avatar,
      systemPrompt: prompt.trim() || undefined,
      model: model.trim() || undefined,
      permission,
      computer,
      cloudBackend: computer === "cloud" ? cloudBackend || "box" : undefined,
      machine: computer === "cloud" ? machine.trim() || undefined : undefined,
    });
  };

  return (
    <div
      data-xlb-new-bot-dialog
      role="dialog"
      aria-modal="true"
      aria-label="新建机器人"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="w-full max-w-sm rounded-2xl border border-hairline/50 bg-panel p-5 text-ink shadow-2xl">
        <h2 className="text-[17px] font-semibold text-ink">新建机器人</h2>
        <div className="mt-1 text-[12px] leading-[16px] text-ink-tertiary">
          档案存后端档案家（/api/bots，执行层按档案装配）+ 壳侧缓存。模型绑定对新会话写 /patch（真后端）。
        </div>

        {/* 名字 */}
        <label className="mt-4 block">
          <span className="text-[12px] font-medium text-ink-secondary">名字</span>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && nameOk) submit();
            }}
            placeholder="例如：小美"
            autoFocus
            className="mt-1.5 w-full rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 text-[13px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
          />
        </label>

        {/* 头像（数字人图片选择器） */}
        <div className="mt-3.5">
          <span className="text-[12px] font-medium text-ink-secondary">头像</span>
          <div className="mt-1.5 flex flex-wrap gap-2" data-xlb-bot-avatar>
            {BOT_AVATAR_IMAGES.map((img) => (
              <button
                key={img.src}
                type="button"
                aria-label={`头像 ${img.label}`}
                title={img.label}
                aria-pressed={avatar === img.src}
                data-xlb-bot-avatar-option
                onClick={() => setAvatar(img.src)}
                className={"size-8 rounded-lg border transition-all " + (avatar === img.src ? "ring-2 ring-accent ring-offset-1 border-accent" : "border-hairline/50 hover:border-accent/50")}
                style={{ cursor: "pointer", background: "transparent" }}
              >
                <img
                  src={img.src}
                  alt={img.label}
                  className="rounded-lg size-8 object-cover"
                  style={{ display: "block", width: "100%", height: "100%" }}
                />
              </button>
            ))}
          </div>
        </div>

        {/* 系统提示词（档案人设 · 2026-12-10 起执行层注入回合, 上限 2000 字） */}
        <label className="mt-3.5 block">
          <span className="text-[12px] font-medium text-ink-secondary">
            系统提示词 <span className="text-ink-tertiary">（档案人设 · 执行层注入）</span>
          </span>
          <textarea
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            rows={2}
            placeholder="可选：这个机器人的口吻 / 人设"
            className="mt-1.5 w-full resize-none rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 text-[13px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
          />
        </label>

        {/* 模型绑定（真后端 /patch, 新会话生效） */}
        <div className="mt-3.5">
          <span className="text-[12px] font-medium text-ink-secondary">
            模型绑定 <span className="text-ink-tertiary">（新会话 /patch 落库 · 可选）</span>
          </span>
          <input
            value={model}
            onChange={(e) => setModel(e.target.value)}
            placeholder="模型名 / 路由关键字，留空 = 默认"
            className="mt-1.5 w-full rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 font-mono text-[12.5px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
          />
          {avail.length > 0 && (
            <div className="mt-1.5 flex flex-wrap gap-1">
              {avail.slice(0, 4).map((p) => (
                <button
                  key={p.name}
                  type="button"
                  onClick={() => setModel(p.default_model!)}
                  className={
                    "rounded-full border px-2 py-0.5 text-[11px] transition-colors " +
                    (model === p.default_model ? "border-accent text-ink" : "border-hairline/50 text-ink-secondary hover:bg-raised")
                  }
                  style={{ cursor: "pointer", background: "transparent" }}
                >
                  {p.display_name || p.name} · {p.default_model}
                </button>
              ))}
            </div>
          )}
        </div>

        {/* 权限倾向（档案 · 三选 radio, 默认 ask-first; 后端同名字段, 执行层映射 P1） */}
        <div className="mt-3.5">
          <span className="text-[12px] font-medium text-ink-secondary">
            权限倾向 <span className="text-ink-tertiary">（档案 · 执行层映射 P1）</span>
          </span>
          <div className="mt-1.5 flex gap-1.5" role="radiogroup" aria-label="权限倾向" data-xlb-bot-perm>
            {XLB_BOT_PERMISSIONS.map((c) => (
              <button
                key={c.value}
                type="button"
                role="radio"
                aria-checked={permission === c.value}
                onClick={() => setPermission(c.value)}
                className={
                  "rounded-full border px-2.5 py-1 text-[12px] transition-colors " +
                  (permission === c.value ? "border-accent bg-control/60 text-ink" : "border-hairline/50 text-ink-secondary hover:bg-raised")
                }
                style={{ cursor: "pointer", background: permission === c.value ? undefined : "transparent" }}
              >
                {c.label}
              </button>
            ))}
          </div>
        </div>

        {/* 执行环境（云电脑）· 2026-12-10 第 4 部分: 用户拍板「这个 bot 云连接的是哪部分云电脑」 */}
        <div className="mt-3.5" data-xlb-bot-computer>
          <span className="text-[12px] font-medium text-ink-secondary">
            执行环境 <span className="text-ink-tertiary">（本 bot 连接的机器 · 档案面）</span>
          </span>
          <div className="mt-1.5 flex gap-1.5">
            {(["local", "cloud"] as const).map((c) => (
              <button
                key={c}
                type="button"
                role="radio"
                aria-checked={computer === c}
                onClick={() => setComputer(c)}
                className={
                  "rounded-full border px-2.5 py-1 text-[12px] transition-colors " +
                  (computer === c ? "border-accent bg-control/60 text-ink" : "border-hairline/50 text-ink-secondary hover:bg-raised")
                }
                style={{ cursor: "pointer", background: computer === c ? undefined : "transparent" }}
              >
                {c === "local" ? "本机" : "云电脑"}
              </button>
            ))}
          </div>
          {computer === "cloud" && (
            <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
              {(["box", "vps"] as const).map((b) => (
                <button
                  key={b}
                  type="button"
                  aria-pressed={cloudBackend === b}
                  onClick={() => setCloudBackend(b)}
                  className={
                    "rounded-full border px-2 py-0.5 text-[11px] transition-colors " +
                    (cloudBackend === b ? "border-accent text-ink" : "border-hairline/50 text-ink-secondary hover:bg-raised")
                  }
                  style={{ cursor: "pointer", background: "transparent" }}
                >
                  {b}
                </button>
              ))}
              <input
                value={machine}
                onChange={(e) => setMachine(e.target.value)}
                placeholder="机器名 / ID（如 bx_demo）"
                className="flex-1 min-w-[140px] rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1 font-mono text-[12px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
              />
            </div>
          )}
        </div>

        {/* OMB CompanionNewBotDialog L64-68 按钮行皮 */}
        <div className="mt-5 flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg px-3 py-2 text-[13px] text-ink-secondary hover:bg-raised"
            style={{ border: "none", cursor: "pointer", background: "transparent" }}
          >
            取消
          </button>
          <button
            type="button"
            data-xlb-new-bot-create
            disabled={!nameOk}
            onClick={submit}
            className="rounded-lg bg-accent px-4 py-2 text-[13px] font-medium text-white disabled:cursor-not-allowed disabled:opacity-50"
            style={{ border: "none", cursor: nameOk ? "pointer" : "not-allowed" }}
          >
            创建
          </button>
        </div>
      </div>
    </div>
  );
}
