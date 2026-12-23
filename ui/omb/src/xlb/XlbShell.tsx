/**
 * 小雷版 Agent — M0 页面壳（设计稿 §3 的骨架：侧栏会话列表 + 线程消息流 + 输入区）。
 *
 * 只复用 OMB 的视觉层（styles.css 设计 token + 皮肤体系 + tailwind v4），
 * 不挂 OMB 的 3.5k 行 store —— M1 再逐块接入 ApprovalCard / ActivityPanel。
 * 数据 = ui/xiaolei-protocol，全部走 /api/sessions（session_adapter，8001 核心）。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Activity, Archive, Bot, CalendarClock, ChevronDown, ChevronRight, Command, Cpu, Copy, CornerUpLeft, Database, GitBranch, Link2, MessageSquare, MessagesSquare, MoreHorizontal, Paperclip, PanelLeftClose, PanelLeftOpen, Plus, Puzzle, Radio, RefreshCw, RotateCw, Send, Server, Square, Target, Users, Wrench, Workflow, X } from "lucide-react";
import {
  createXlbApi,
  xlbApiBase,
  type XlbEventSink,
  type XlbProviderHealth,
  type XlbAgentRow,
  type XlbPluginRow,
  type XlbToolRow,
  type XlbToolStep,
  type XlbProviderRow,
  type XlbMcpServerRow,
  type XlbDashboard,
  type XlbOrchestrate,
  type XlbWorkflowRuns,
  type XlbGroup,
  type XlbLoop,
  type XlbGoalLoopDriver,
  type XlbSchedule,
  type XlbScheduleDriver,
  type XlbWebhook,
  type XlbCheckpoint,
  type XlbBot,
} from "./xlb-api";
import type { XlbMessage, XlbSession } from "../../../xiaolei-protocol/protocol";
import { ChatMarkdown } from "../components/ChatMarkdown";
import { GlassScroller } from "../components/GlassScrollFrame";
import { MessageActions, messageActionClass } from "./xlb-message-actions";
import { XlbDayDivider, dayKey } from "./xlb-day-divider";
import { ApprovalCard, upsertApproval, type XlbApprovalReq } from "./ApprovalCard";
import { ProviderHealthChip } from "./ProviderHealthChip";
import { SkinPickerPanel } from "./SkinPickerPanel";
import { XlbModelChip } from "./xlb-model-chip";
import { AgentActivity } from "./AgentActivity";
import { ToolSteps, normalizeToolStep, upsertToolSteps, type ToolStepSource } from "./ToolSteps";
import { PlazaView } from "./xlb-views/PlazaView";
import { ToolsView } from "./xlb-views/ToolsView";
import { ProvidersView } from "./xlb-views/ProvidersView";
import { McpView } from "./xlb-views/McpView";
import { DevicesView } from "./xlb-views/DevicesView";
import { XiaoleiView } from "./xlb-views/XiaoleiView";
import { PulseView } from "./xlb-views/PulseView";
import { DagView } from "./xlb-views/DagView";
import { WfView } from "./xlb-views/WfView";
import { GroupView } from "./xlb-views/GroupView";
import { GoalLoopView } from "./xlb-views/GoalLoopView";
import { AutomationsView } from "./xlb-views/AutomationsView";
import { LiveView } from "./xlb-views/LiveView";
import { XlbBusyPresence } from "./xlb-presence";
import { XlbOnboarding } from "./xlb-onboarding";
import { XlbCommandPalette } from "./xlb-command-palette";
import { XlbAppsPanel, type XlbAppsSurface } from "./xlb-apps-panel";
import { XlbBotPanel } from "./xlb-bot-panel";
import { XlbArchivedBotRow } from "./xlb-archived-bots";
import { XlbPlusMenu } from "./xlb-new-menu";
/**
 * 2026-10-29 loop 批 16: 壳侧 bot 档案（创造机器人 · 方案 A, 用户拍板）——
 * 档案存 localStorage（xlb-bots-v1 / xlb-session-bot-v1 双键, 后端零改动）；
 * 对话按 bot 归属切列表（未打标 → 内置小雷桶; 已删 bot 的会话回落小雷桶）；
 * 系统提示词/权限倾向 = 档案面（执行层不读, B 记案）; 模型绑定 = 新会话 /patch 真后端。
 */
import {
  XLB_BUILTIN_BOT,
  XlbBotAvatar,
  XlbNewBotDialog,
  createBotProfile,
  loadArchivedBots,
  loadSessionBotMap,
  loadUserBots,
  saveArchivedBots,
  saveSessionBotMap,
  saveUserBots,
  sessionsForBot,
  tagSessionForBot,
  visibleSessions,
  PERM_TO_BACKEND,
  botArchiveSyncPayload,
  type ArchivedBotEntry,
  type XlbBotProfile,
  type XlbNewBotInput,
} from "./xlb-bot-profiles";

type ViewId = "chat" | "plaza" | "tools" | "providers" | "mcp" | "devices" | "xiaolei" | "pulse" | "dag" | "wf" | "group" | "goal" | "automation" | "live";

const VIEWS: Array<{ id: ViewId; label: string; icon: React.ComponentType<{ size?: number; className?: string }> }> = [
  { id: "chat", label: "会话", icon: MessageSquare },
  { id: "plaza", label: "插件市场", icon: Puzzle },
  { id: "tools", label: "工具", icon: Wrench },
  { id: "providers", label: "模型", icon: Cpu },
  { id: "mcp", label: "MCP", icon: Server },
  { id: "devices", label: "设备/服务器", icon: Link2 },
  { id: "xiaolei", label: "~/.xiaolei 数据中心", icon: Database },
  { id: "pulse", label: "Pulse", icon: Activity },
  { id: "dag", label: "编排", icon: GitBranch },
  { id: "wf", label: "JS 编排", icon: Workflow },
  { id: "group", label: "群", icon: Users },
  { id: "goal", label: "目标/循环", icon: Target },
  { id: "automation", label: "自动化", icon: CalendarClock },
  { id: "live", label: "实时画面", icon: Radio },
];

type ApiError = string | null;

function timeLabel(ts: number): string {
  const d = new Date(ts * 1000);
  return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/** 会话标题槽：首条用户消息截 28 字, 缺席退回会话 id */
function sessionTitle(s: XlbSession): string {
  return s.messages.find((m) => m.role === "user")?.content?.slice(0, 28) || `会话 ${s.id}`;
}

/** 2026-10-26 批 D: 消息复制（navigator.clipboard, 非安全上下文静默失败） */
async function copyMessageText(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    /* clipboard 不可用 → 静默 */
  }
}

/** busy 期间 SSE 静默多久就 getSession 对账一次（毫秒）。
 *  实测（2026-10-25）：8801 网关把 /events 长连接静默掐掉后 EventSource 可能一直不重连
 *  → onReconnect 永不触发 → done/tool 事件全丢 → busy 永不清（UI 卡「运行中」）。
 *  兜底：busy 且本时长静默 ≥ 该值 → 对账一次，服务端 status 回 idle 即清 busy。 */
export const BUSY_RECONCILE_SILENCE_MS = 10_000;

/** now 距 lastEventAt 是否已静默够久（纯函数, 守卫可测）。 */
export function busyReconcileDue(
  now: number,
  lastEventAt: number,
  silenceMs: number = BUSY_RECONCILE_SILENCE_MS,
): boolean {
  return now - lastEventAt >= silenceMs;
}

/**
 * 2026-11-25: 侧栏会话行（会话隐藏功能重构）——旧实现是单一 `<button>`（button 套 button
 * 非法 HTML）, 现按 OMB SidebarThreadRow 结构（ui/omb/src/components/SidebarThreadRow.tsx:335-339）:
 * 外层 div role=button（保留点击/Enter 打开语义）+ 行尾 hover「⋯」小按钮 → 极简行内菜单
 * 仅「隐藏会话」一项, 两步 arming（GroupView armDel 口径: 第一次点→「确认隐藏？(3s)」,
 * 3s 内再点才执行 onHide; 隐藏≠删除, 后端数据保留, 仅从侧栏列表消失）
 */
export function XlbSessionRow({
  s,
  isActive,
  onOpen,
  onHide,
}: {
  s: XlbSession;
  isActive: boolean;
  onOpen: () => void;
  onHide: () => void;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [armHide, setArmHide] = useState(false);
  const disarmTimer = useRef<number | null>(null);
  useEffect(() => () => {
    if (disarmTimer.current !== null) window.clearTimeout(disarmTimer.current);
  }, []);

  const pickHide = () => {
    if (!armHide) {
      setArmHide(true);
      disarmTimer.current = window.setTimeout(() => setArmHide(false), 3000);
      return;
    }
    if (disarmTimer.current !== null) window.clearTimeout(disarmTimer.current);
    setArmHide(false);
    setMenuOpen(false);
    onHide();
  };

  return (
    <div
      role="button"
      tabIndex={0}
      data-xlb-session-row={s.id}
      onClick={onOpen}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onOpen();
        }
      }}
      className={
        "group relative flex w-full min-w-0 cursor-pointer items-start gap-2.5 rounded-xl px-2 py-2 text-left transition-colors hover:bg-raised/40 focus-visible:ring-1 focus-visible:ring-accent/60 outline-none " +
        (isActive ? "bg-raised/60" : "")
      }
      style={{ border: "none", marginBottom: 2 }}
    >
      <span
        aria-hidden="true"
        className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-lg bg-control/70 text-accent"
      >
        <MessageSquare size={14} />
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-center gap-1.5">
          <span className="min-w-0 flex-1 truncate text-[13px] font-medium leading-5 text-ink">{sessionTitle(s)}</span>
          {s.status === "running" && (
            <span className="shrink-0 text-[11px] text-accent" aria-label="运行中">
              ●
            </span>
          )}
          {s.hidden && (
            <span className="shrink-0 rounded-full border border-hairline/60 px-1.5 text-[10px] leading-4 text-ink-tertiary">
              已隐藏
            </span>
          )}
          <span className="shrink-0 text-[11px] tabular-nums text-ink-tertiary">{timeLabel(s.created)}</span>
        </span>
        <span className="mt-0.5 block truncate text-[11px] leading-4 text-ink-tertiary">
          #{s.id} · {s.model || "default"}
        </span>
      </span>
      <button
        type="button"
        data-xlb-session-more={s.id}
        aria-label="会话操作"
        title="会话操作"
        onClick={(e) => {
          e.stopPropagation();
          setMenuOpen((v) => !v);
        }}
        className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-md text-ink-tertiary opacity-0 transition-opacity hover:bg-raised hover:text-ink group-hover:opacity-100"
        style={{ border: "none", background: "transparent", cursor: "pointer" }}
      >
        <MoreHorizontal size={14} aria-hidden="true" />
      </button>
      {menuOpen && (
        <>
          <div className="fixed inset-0 z-10" aria-hidden="true" onClick={(e) => {
            e.stopPropagation();
            setMenuOpen(false);
          }} />
          <div
            data-xlb-session-menu={s.id}
            className="absolute right-2 top-full z-20 mt-0.5 min-w-[92px] rounded-lg border border-hairline/60 bg-panel p-1 shadow-[0_4px_12px_rgb(0_0_0/0.18)]"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              type="button"
              data-xlb-session-hide={s.id}
              onClick={pickHide}
              title={armHide ? "再点一次确认隐藏该会话（数据保留, 可恢复）" : "隐藏该会话（仅从侧栏列表消失, 数据保留）"}
              className={
                "flex w-full items-center rounded-md px-2 py-1.5 text-left text-[12px] transition-colors " +
                (armHide ? "bg-danger/10 text-danger" : "text-ink hover:bg-raised")
              }
              style={{ border: "none", background: armHide ? undefined : "transparent", cursor: "pointer" }}
            >
              {armHide ? "确认隐藏？(3s)" : "隐藏会话"}
            </button>
          </div>
        </>
      )}
    </div>
  );
}

/**
 * 2026-12-11 用户要求「机器人可以直接删」：bot 行尾加「⋯」菜单（hover 显形, 抄 XlbSessionRow 行内菜单皮），
 * 内含「删除机器人」两步 arming（第一次点→「确认删除？(3s)」, 3s 内再点才执行 onArchive）。
 * 删除=归档（archiveBot 口径, 数据零损失, 可恢复）—— 非内置小雷才可删（builtin 行不渲染 ⋯ 菜单）。
 */
export function XlbBotRow({
  b,
  i,
  count,
  busy,
  isActive,
  onOpen,
  onArchive,
}: {
  b: XlbBotProfile;
  i: number;
  count: number;
  busy: boolean;
  isActive: boolean;
  onOpen: () => void;
  onArchive: (botId: string) => void;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [armDel, setArmDel] = useState(false);
  const disarmTimer = useRef<number | null>(null);
  useEffect(() => () => {
    if (disarmTimer.current !== null) window.clearTimeout(disarmTimer.current);
  }, []);

  const pickArchive = () => {
    if (!armDel) {
      setArmDel(true);
      disarmTimer.current = window.setTimeout(() => setArmDel(false), 3000);
      return;
    }
    if (disarmTimer.current !== null) window.clearTimeout(disarmTimer.current);
    setArmDel(false);
    setMenuOpen(false);
    onArchive(b.id);
  };

  return (
    <div
      data-xlb-bot-row={b.id}
      data-tour={i === 0 ? "xlb-bot-row" : undefined}
      role="button"
      tabIndex={0}
      aria-current={isActive ? "page" : undefined}
      title={`${b.name} · ${b.builtin ? "小雷版 Agent" : "用户 bot"} · ${count} 对话 · 打开对话`}
      onClick={() => { void onOpen(); }}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          void onOpen();
        }
      }}
      className={
        "group relative flex w-full cursor-pointer items-center gap-2.5 rounded-xl py-2 pl-2 pr-3 text-left outline-none transition-colors duration-150 focus-visible:ring-1 focus-visible:ring-accent/60 hover:bg-raised/50"
      }
    >
      <XlbBotAvatar profile={b} mode={busy ? "working" : "idle"} size={36} />
      <span className="min-w-0 flex-1">
        <span className="block truncate text-[14px] font-semibold leading-5 text-ink">{b.name}</span>
        <span className="block truncate text-[11px] leading-4 text-ink-tertiary">
          {b.builtin ? "小雷版 Agent" : "用户 bot"} · {count} 对话
        </span>
      </span>
      {!b.builtin && (
        <button
          type="button"
          data-xlb-bot-more={b.id}
          aria-label="机器人操作"
          title="机器人操作"
          onClick={(e) => {
            e.stopPropagation();
            setMenuOpen((v) => !v);
          }}
          className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-md text-ink-tertiary opacity-0 transition-opacity hover:bg-raised hover:text-ink group-hover:opacity-100"
          style={{ border: "none", background: "transparent", cursor: "pointer" }}
        >
          <MoreHorizontal size={14} aria-hidden="true" />
        </button>
      )}
      {menuOpen && !b.builtin && (
        <>
          <div className="fixed inset-0 z-10" aria-hidden="true" onClick={(e) => {
            e.stopPropagation();
            setMenuOpen(false);
          }} />
          <div
            data-xlb-bot-menu={b.id}
            className="absolute right-2 top-full z-20 mt-0.5 min-w-[110px] rounded-lg border border-hairline/60 bg-panel p-1 shadow-[0_4px_12px_rgb(0_0_0/0.18)]"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              type="button"
              data-xlb-bot-delete={b.id}
              onClick={pickArchive}
              title={armDel ? "再点一次确认删除该机器人（归档, 可恢复）" : "删除该机器人（归档, 数据零损失）"}
              className={
                "flex w-full items-center rounded-md px-2 py-1.5 text-left text-[12px] transition-colors " +
                (armDel ? "bg-danger/10 text-danger" : "text-ink hover:bg-raised")
              }
              style={{ border: "none", background: armDel ? undefined : "transparent", cursor: "pointer" }}
            >
              {armDel ? "确认删除？(3s)" : "删除机器人"}
            </button>
          </div>
        </>
      )}
    </div>
  );
}

/**
 * 2026-12-11 用户要求「群聊也可以直接删」：侧栏群行尾加「⋯」菜单（hover 显形, 抄 XlbBotRow 行内菜单皮），
 * 内含「删除群聊」两步 arming（第一次点→「确认删除？(3s)」, 3s 内再点才执行 onDelete）。
 * 行本身从 <button> 换成 <div role=button>（⋯ 菜单是嵌套 button, 不能塞在 button 里 = 非法 HTML + 嵌套点击）。
 */
export function XlbGroupRow({
  g,
  isSel,
  onOpen,
  onDelete,
}: {
  g: XlbGroup;
  isSel: boolean;
  onOpen: () => void;
  onDelete: (gid: string) => void;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [armDel, setArmDel] = useState(false);
  const disarmTimer = useRef<number | null>(null);
  useEffect(() => () => {
    if (disarmTimer.current !== null) window.clearTimeout(disarmTimer.current);
  }, []);

  const pickDelete = () => {
    if (!armDel) {
      setArmDel(true);
      disarmTimer.current = window.setTimeout(() => setArmDel(false), 3000);
      return;
    }
    if (disarmTimer.current !== null) window.clearTimeout(disarmTimer.current);
    setArmDel(false);
    setMenuOpen(false);
    onDelete(g.gid);
  };

  return (
    <div
      data-xlb-group-row={g.gid}
      role="button"
      tabIndex={0}
      title={`${g.name} · ${g.member_sids.length} 个成员${g.lead_sid ? " · ⚑ lead" : ""} · 打开群聊`}
      onClick={() => { void onOpen(); }}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          void onOpen();
        }
      }}
      className={
        "group relative flex w-full min-w-0 cursor-pointer items-start gap-2.5 rounded-xl px-2 py-2 text-left transition-colors outline-none focus-visible:ring-1 focus-visible:ring-accent/60 " +
        (isSel ? "bg-raised/60" : "hover:bg-raised/40")
      }
      style={{ border: "none", marginBottom: 3 }}
    >
      <span
        aria-hidden="true"
        className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-lg bg-control/70 text-accent"
      >
        <Users size={14} />
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-center gap-1.5">
          <span className="min-w-0 flex-1 truncate text-[13px] font-medium leading-5 text-ink">{g.name}</span>
          {g.lead_sid ? (
            <span className="shrink-0 text-[11px] text-accent" aria-label="lead">⚑</span>
          ) : null}
        </span>
        <span className="mt-0.5 block truncate text-[11px] leading-4 text-ink-tertiary">
          {g.member_sids.length} 成员
        </span>
      </span>
      <button
        type="button"
        data-xlb-group-more={g.gid}
        aria-label="群操作"
        title="群操作"
        onClick={(e) => {
          e.stopPropagation();
          setMenuOpen((v) => !v);
        }}
        className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-md text-ink-tertiary opacity-0 transition-opacity hover:bg-raised hover:text-ink group-hover:opacity-100"
        style={{ border: "none", background: "transparent", cursor: "pointer" }}
      >
        <MoreHorizontal size={14} aria-hidden="true" />
      </button>
      {menuOpen && (
        <>
          <div className="fixed inset-0 z-10" aria-hidden="true" onClick={(e) => {
            e.stopPropagation();
            setMenuOpen(false);
          }} />
          <div
            data-xlb-group-menu={g.gid}
            className="absolute right-2 top-full z-20 mt-0.5 min-w-[100px] rounded-lg border border-hairline/60 bg-panel p-1 shadow-[0_4px_12px_rgb(0_0_0/0.18)]"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              type="button"
              data-xlb-group-delete={g.gid}
              onClick={pickDelete}
              title={armDel ? "再点一次确认删除该群" : "删除该群"}
              className={
                "flex w-full items-center rounded-md px-2 py-1.5 text-left text-[12px] transition-colors " +
                (armDel ? "bg-danger/10 text-danger" : "text-ink hover:bg-raised")
              }
              style={{ border: "none", background: armDel ? undefined : "transparent", cursor: "pointer" }}
            >
              {armDel ? "确认删除？(3s)" : "删除群聊"}
            </button>
          </div>
        </>
      )}
    </div>
  );
}

export function XlbShell() {
  const api = useMemo(() => createXlbApi(), []);
  const [sessions, setSessions] = useState<XlbSession[]>([]);
  const [active, setActive] = useState<XlbSession | null>(null);
  const [live, setLive] = useState<string>(""); // 流式 token 累计
  const [busy, setBusy] = useState(false);
  // SSE 静默对账兜底：最近一次收到任何 SSE 事件（或主动对账）的时钟
  const lastEventAtRef = useRef(0);
  /** 2026-10-26 批 C: 聊天输入框 ref（⌘K 面板 ⚡ engine 行 onPrefill 后聚焦） */
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const [input, setInput] = useState("");
  /** 2026-12-06 P0: 已上传附件（路径拼进消息让 agent read_file 读） */
  const [attachments, setAttachments] = useState<Array<{ name: string; path: string; size: number }>>([]);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [apiErr, setApiErr] = useState<ApiError>(null);
  const [pendingApprovals, setPendingApprovals] = useState<XlbApprovalReq[]>([]);
  // 2026-10-26 批 2: 已决审批留在场（settled 单行降级, 本轮结束清）, 封顶 5 条
  const [resolvedApprovals, setResolvedApprovals] = useState<{ req: XlbApprovalReq; decision: "allow" | "deny" }[]>([]);
  // M1.7 provider 健康灯 + 子代理活动抽屉（薄路由轮询）
  const [health, setHealth] = useState<XlbProviderHealth | null>(null);
  const [agents, setAgents] = useState<XlbAgentRow[]>([]);
  const [activityOpen, setActivityOpen] = useState(false);
  // 2026-11-25 用户反馈「侧栏折叠按钮没法用」：折叠/展开侧栏（320px ↔ 52px 竖条）。
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  /** 2026-10-26 批 C: 全量 CLI 命令目录面板（⌘K / 顶栏按钮开合；面板自身挂全局键） */
  const [paletteOpen, setPaletteOpen] = useState(false);
  /** 2026-10-26 任务#24: Apps 玻璃面板（插件 / MCP 两 filter 面, OMB PluginsPanel 骨架; null = 关）＋ 会话列「＋」下拉开合 */
  const [apps, setApps] = useState<XlbAppsSurface | null>(null);
  const [plusOpen, setPlusOpen] = useState(false);
  /** 2026-10-28 loop 批 14: 小雷 bot 信息侧滑面板（点顶栏身份 pill 开; OMB bot-panel 皮源, 只上壳有后端项） */
  const [botPanelOpen, setBotPanelOpen] = useState(false);
  /** 2026-10-29 loop 批 16: 壳侧 bot 档案（方案 A, localStorage 双键, 后端零改动）——
      userBots = 用户 bot 档案（内置小雷 XLB_BUILTIN_BOT 不在其中）；
      sessionBotMap = 会话→bot 归属 mapping（未打标 → 内置小雷桶, 已删 bot 的会话回落小雷桶）；
      expandedBotId 替代批 15 sessionsOpen 布尔（展开哪个 bot 的对话列表, "" = 全收拢, 默认内置小雷） */
  const [userBots, setUserBots] = useState<XlbBotProfile[]>(() => loadUserBots());
  const [sessionBotMap, setSessionBotMap] = useState<Record<string, string>>(() => loadSessionBotMap());
  const [expandedBotId, setExpandedBotId] = useState<string>("");
  /** 批 16: 新建机器人对话框（＋ 菜单「新建机器人」项开; OMB CompanionNewBotDialog 皮） */
  const [newBotOpen, setNewBotOpen] = useState(false);
  /** 2026-11-25: 已归档机器人（"删除 bot"=移进归档, 档案保留可恢复; 壳侧 localStorage 键
      xlb-archived-bots-v1, 后端零改动）。入口 = bot 行 hover ⋯ 菜单「归档机器人」;
      恢复/彻底删除面 = 侧栏常驻「已归档机器人 (N)」区（XlbArchivedBotRow 行, N=0 整区不显） */
  const [archivedBots, setArchivedBots] = useState<ArchivedBotEntry[]>(() => loadArchivedBots());
  /** 2026-11-25: 「已归档机器人」区折叠（默认展开; 同「已隐藏会话」区口径, 收拢后只剩头部行 + 计数） */
  const [archivedBotsSectionOpen, setArchivedBotsSectionOpen] = useState(true);
  // 批 16: bot 列表 = 内置小雷 + userBots（归属判定与展开过滤用）
  const allBots = [XLB_BUILTIN_BOT, ...userBots];
  const aliveBotIds = allBots.map((b) => b.id);
  /** BOT 大圈 P0（2026-10-31 用户拍板「上面是机器人，下面是群聊」）: 侧栏「群」区 ——
      groupSel = 侧栏选中的群 gid（传 GroupView selectedGid 跳转 + 行高亮）；
      groupCreateNonce = 侧栏「＋ 新建群」计数（传 GroupView createNonce, 增大即自动开建群表单） */
  const [groupSel, setGroupSel] = useState("");
  const [groupCreateNonce, setGroupCreateNonce] = useState(0);
  /** 2026-12-06 P0: 全局模型选择（~/.xiaolei/model_selection.json，CLI/桌面端同一入口） */
  const [globalModel, setGlobalModel] = useState({ model: "", provider: "", display: "default" });
  /** 2026-11-25: 会话过滤（visibleSessions 纯函数: 未隐藏, 或 正是 active —— OMB 口径; GET /api/sessions 仍返回全部, 非 UI 消费者契约不变, 过滤只在这里） */
  const visibleList = useMemo(() => visibleSessions(sessions, active?.id ?? null), [sessions, active]);
  // 任务#2 运行步骤条：live（轻引擎 tool 事件）或 ledger（信任模式 done 后账本回放兜底）
  const [steps, setSteps] = useState<XlbToolStep[]>([]);
  const [stepsSource, setStepsSource] = useState<ToolStepSource>("live");
  const listRef = useRef<HTMLDivElement>(null);
  // M3 扩展广场：视图切换 + 按需取数（切到哪个视图才拉哪个数据；优雅降级空表不弹窗）
  const [view, setView] = useState<ViewId>("chat");
  const [viewLoading, setViewLoading] = useState(false);
  const [viewNote, setViewNote] = useState<string | undefined>(undefined);
  const [plugins, setPlugins] = useState<XlbPluginRow[]>([]);
  const [toolRows, setToolRows] = useState<XlbToolRow[]>([]);
  const [toolMeta, setToolMeta] = useState<{ builtin: number; mcp: number; note?: string }>({ builtin: 0, mcp: 0 });
  const [providerRows, setProviderRows] = useState<XlbProviderRow[]>([]);
  const [mcpRows, setMcpRows] = useState<XlbMcpServerRow[]>([]);
  const [dash, setDash] = useState<XlbDashboard | null>(null);
  const [orch, setOrch] = useState<XlbOrchestrate | null>(null);
  const [wfRuns, setWfRuns] = useState<XlbWorkflowRuns | null>(null);
  const [groups, setGroups] = useState<XlbGroup[]>([]);
  const [loops, setLoops] = useState<XlbLoop[]>([]);
  const [goalDriver, setGoalDriver] = useState<XlbGoalLoopDriver | null>(null);
  const [schedules, setSchedules] = useState<XlbSchedule[]>([]);
  const [scheduleDriver, setScheduleDriver] = useState<XlbScheduleDriver | null>(null);
  const [webhooks, setWebhooks] = useState<XlbWebhook[]>([]);
  const [checkpoints, setCheckpoints] = useState<XlbCheckpoint[]>([]);
  // 快捷命令（2026-10-25）: 输入框 `/` 弹菜单, 数据源 GET /api/sessions/commands（单源=后端 UI_COMMANDS）
  const [cmds, setCmds] = useState<{ name: string; desc: string; example?: string; engine?: boolean }[]>([]);
  const [cmdHi, setCmdHi] = useState(0);

  const loadView = useCallback(
    async (v: ViewId) => {
      setViewLoading(true);
      setViewNote(undefined);
      try {
        if (v === "plaza") setPlugins((await api.listPlugins()).plugins);
        else if (v === "tools") {
          const r = await api.listTools();
          setToolRows(r.tools);
          setToolMeta({ builtin: r.builtin_count, mcp: r.mcp_count, note: r.note });
        } else if (v === "providers") setProviderRows((await api.listProviders()).providers);
        else if (v === "mcp") setMcpRows((await api.listMcp()).servers);
        else if (v === "pulse") setDash(await api.dashboard());
        else if (v === "dag") setOrch(await api.orchestrate(3));
        else if (v === "wf") setWfRuns(await api.workflowRuns(3));
        else if (v === "group") setGroups(await api.listGroups());
        else if (v === "goal") {
          const r = await api.listLoops();
          setLoops(r.loops);
          setGoalDriver(r.driver);
        } else if (v === "automation") {
          const [s, w, d, c] = await Promise.all([
            api.listSchedules(),
            api.listWebhooks(),
            api.scheduleDriver().catch(() => null),
            api.listCheckpoints().catch(() => ({ checkpoints: [] as XlbCheckpoint[] })),
          ]);
          setSchedules(s.schedules);
          setWebhooks(w.webhooks);
          setScheduleDriver(d);
          setCheckpoints(c.checkpoints);
        }
      } catch (e) {
        // 薄路由优雅降级：网络失败保持旧值并给 note，不抛到全局 apiErr
        setViewNote(e instanceof Error ? e.message : String(e));
      } finally {
        setViewLoading(false);
      }
    },
    [api],
  );

  useEffect(() => {
    if (view !== "chat") void loadView(view);
  }, [view, loadView]);

  // 全局模型选择（~/.xiaolei/model_selection.json）—— 顶栏显示真值，与 CLI/桌面端同源
  useEffect(() => {
    api.xlbModelSelection()
      .then(setGlobalModel)
      .catch(() => setGlobalModel({ model: "", provider: "", display: "default" }));
  }, [api]);

  // 快捷命令菜单数据（GET /api/sessions/commands 单源; 失败静默 → 菜单不出, 不阻塞聊天）
  useEffect(() => {
    api.listCommands().then((d) => setCmds(d.commands || [])).catch(() => setCmds([]));
  }, [api]);

  // `/` 候选（2026-10-25）: 输入以 / 开头且尚未出现空格（还在打命令词）时按前缀过滤;
  // 打空格后候选消失, 继续敲命令参数
  const slashCands =
    active && !busy && input.startsWith("/") && !input.includes(" ")
      ? cmds.filter((c) => c.name.startsWith(input.slice(1).toLowerCase()))
      : [];
  useEffect(() => {
    setCmdHi(0);
    setBotHi(0);
  }, [input]);

  // `@` 候选（2026-12-12, OMB @-mention 体验对齐 / 快挑）: 输入末尾 @ token 未闭合
  // （@ 后还没打空格, 可出现在句中）→ 按名字前缀过滤可派活 bot。数据源 = 后端档案家
  // /api/bots 滤「非归档/非内置」—— 与服务端 parse_bot_mention（handoff_bot_candidates）
  // 同一口径, 壳侧 localStorage roster 只作 UI 列表主源不作路由源。
  // Enter/Tab 填入 "@name "（空格闭合 token → 服务端 @ 路由派活 + 结果定向私回本会话）。
  const [botRoster, setBotRoster] = useState<XlbBot[]>([]);
  const [botHi, setBotHi] = useState(0);
  const openMention = active && !busy ? input.match(/@([^\s@]*)$/) : null;
  useEffect(() => {
    if (!openMention) return;
    api
      .listBots()
      .then((d) =>
        setBotRoster((d.bots || []).filter((b) => !b.archived && !b.builtin && (b.name || "").trim())),
      )
      .catch(() => setBotRoster([]));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openMention !== null, api]);
  const mentionCands = openMention
    ? botRoster.filter((b) => b.name.toLowerCase().startsWith(openMention[1].toLowerCase())).slice(0, 8)
    : [];
  const applyMention = (name: string) => {
    if (!openMention) return;
    setInput(input.slice(0, input.length - openMention[0].length) + `@${name} `);
  };

  // Pulse 30s 刷新（账本/延迟聚合代价低；health 已有 15s 轮询复用）
  useEffect(() => {
    if (view !== "pulse") return;
    const t = window.setInterval(() => void loadView("pulse"), 30000);
    return () => window.clearInterval(t);
  }, [view, loadView]);

  // 目标/循环 30s 刷新（外层循环状态 + watch 驱动；与 Pulse 同口径）
  useEffect(() => {
    if (view !== "goal") return;
    const t = window.setInterval(() => void loadView("goal"), 30000);
    return () => window.clearInterval(t);
  }, [view, loadView]);

  // 自动化 30s 刷新（计划下次触发时刻 + webhook 触发计数）
  useEffect(() => {
    if (view !== "automation") return;
    const t = window.setInterval(() => void loadView("automation"), 30000);
    return () => window.clearInterval(t);
  }, [view, loadView]);

  // 模型切换闭环：provider 卡片 → 当前会话模型切到该 provider 默认模型（/patch）→ 回聊天
  const dispatchProvider = useCallback(
    async (p: XlbProviderRow) => {
      if (!p.default_model) return;
      try {
        let target = active && active.status !== "running" ? active : null;
        if (!target) {
          // 2026-12-02: 新会话默认走真核（auto_approve=true）——轻引擎只有
          // read_file/list_files/write_file/run_shell，看不到 computer_*/browser_*
          // 自动化工具。真核加载完整 V2 工具表，UI 开关仍可手动切回严格模式。
          target = await api.createSession({ auto_approve: true });
          // 批 16: 新会话归属「当前展开的 bot」（全收拢 → 内置小雷桶）; 写 localStorage mapping
          const ownerBotId = expandedBotId !== "" ? expandedBotId : XLB_BUILTIN_BOT.id;
          const tid = target.id;
          setSessionBotMap((cur) => {
            const next = tagSessionForBot(cur, tid, ownerBotId);
            saveSessionBotMap(next);
            return next;
          });
          setSessions((cur) => [target!, ...cur.filter((x) => x.id !== target!.id)]);
        }
        setView("chat");
        // P1-1 修（2026-10-28）: 模型切换必须 /patch 落库 —— 旧代码只乐观本地显示,
        // 后端会话 model 不变, 下一轮仍按旧模型执行, 刷新后显示值回弹
        const s = await api.patch(target.id, { model: p.default_model });
        setActive((cur) => (cur && cur.id === s.id ? { ...cur, ...s, id: s.id } : s));
        setSessions((cur) => cur.map((x) => (x.id === s.id ? { ...x, ...s, id: s.id } : x)));
        setApiErr(null);
      } catch (err) {
        setApiErr(err instanceof Error ? err.message : String(err));
      }
    },
    [api, active, expandedBotId],
  );

  // M1.7 健康灯：15s 轮询（薄路由只读一份 JSONL，代价低；后端不可用保持旧值）
  useEffect(() => {
    let stopped = false;
    const tick = async () => {
      try {
        const h = await api.providerHealth();
        if (!stopped) setHealth(h);
      } catch {
        /* 保持旧值 */
      }
    };
    void tick();
    const t = window.setInterval(() => void tick(), 15000);
    return () => {
      stopped = true;
      window.clearInterval(t);
    };
  }, [api]);

  // M1.7 活动抽屉：运行中且展开时 3s 轮询在飞子代理；结束/收起即停
  const activeId = active?.id ?? "";
  useEffect(() => {
    if (!activityOpen || !busy || !activeId) return;
    let stopped = false;
    const tick = async () => {
      try {
        const r = await api.listSessionAgents(activeId);
        if (!stopped) setAgents(r.agents);
      } catch {
        /* 保持旧值 */
      }
    };
    void tick();
    const t = window.setInterval(() => void tick(), 3000);
    return () => {
      stopped = true;
      window.clearInterval(t);
    };
  }, [api, activityOpen, busy, activeId]);

  // 会话列表
  const refresh = useCallback(async () => {
    try {
      setApiErr(null);
      const list = await api.listSessions();
      setSessions(list);
    } catch (e) {
      setApiErr(e instanceof Error ? e.message : String(e));
    }
    // BOT 大圈 P0: 侧栏「群」区要壳级数据源 —— 与首屏会话一起拉（静默失败,
    // 群视图 loadView/onGroupsChanged 会再拉, 不阻塞会话刷新）
    void api.listGroups().then(setGroups).catch(() => {});
  }, [api]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  /** 2026-12-11 用户要求「群聊也可以直接删」：侧栏群行 ⋯ 菜单删群（壳侧直接调后端 + 回刷列表）。
      删的是当前选中群则把 groupSel 清掉（群视图 effect 会回落到下一个群/空态）。 */
  const deleteGroupFromSidebar = useCallback(
    async (gid: string) => {
      try {
        await api.deleteGroup(gid);
        const gs = await api.listGroups();
        setGroups(gs);
        if (groupSel === gid) setGroupSel("");
      } catch (e) {
        setApiErr(e instanceof Error ? e.message : String(e));
      }
    },
    [api, groupSel],
  );

  // B1 2026-10-30 存量回填: sessionBotMap 里已有映射但后端会话尚无 bot 字段的会话
  // 静默补发 patch（幂等: 后端已有 bot 字段则跳过）。
  // 批 17b（2026-10-30 遗留项 2）: 旧版 botBackfilled ref 只对首屏会话补一次，
  // 滚动分页加载的新会话不补。改为按 session id 记录已补集合（botBackfilledSet），
  // sessions 列表每次变化（含分页追加）时对「尚未补过」的会话逐条判定补发，
  // 已补过的（集合里）不再重复；后端已有 bot 字段的（幂等）也不补。
  const botBackfilledSet = useRef<Set<string>>(new Set());
  useEffect(() => {
    if (sessions.length === 0) return;
    const map = loadSessionBotMap();
    const knownBots = new Set(userBots.map((b) => b.id));
    const seen = botBackfilledSet.current;
    // 只对「映射到现存 user bot 且后端尚无 bot 字段且尚未补过」的会话补发
    sessions.forEach((s) => {
      if (seen.has(s.id)) return;
      seen.add(s.id);
      const ownerBot = map[s.id];
      if (!ownerBot || ownerBot === XLB_BUILTIN_BOT.id) return;  // 内置桶不补
      if (!knownBots.has(ownerBot)) return;                         // 已删 bot 不补
      if ((s as any).bot) return;                                    // 后端已有 bot 字段（幂等跳过）
      api.patch(s.id, { bot: ownerBot }).catch(() => { /* 静默降级 */ });
    });
  }, [sessions, api, userBots]); // sessions 每次变化（含分页追加）都对新会话补发

  // 打开一个会话：载入历史 + 挂 SSE
  // 状态对账（industrial）：真后端 sse_generator 不重放，断线期间 Queue 事件会丢；
  // done/error 后后端已把回复 append 进 messages（_run_agent 落账），客户端不再
  // 本地追加气泡，一律 getSession 取服务端权威数据覆盖 active。
  const sync = useCallback(
    // P2-4 修（2026-10-28）: done/error 事件后调 sync 传 reassertBusy=false —— 后端 put(done)
    // 早于 _run_agent finally 置 idle, getSession 落在该窗口读到 running 会把 busy 误弹回
    // true, 顶栏闪「运行中」+ stop 钮重现（5s 轮询会自愈但闪是真的）。重连对账与 5s
    // 静默对账保持默认 true（错过 done 需要靠它重新置 busy）。
    async (sid: string, reassertBusy = true) => {
      try {
        const s = await api.getSession(sid);
        setActive((cur) => (cur && cur.id === s.id ? s : cur));
        if (reassertBusy) setBusy(s.status === "running");
        setLive("");
      } catch {
        /* 会话可能刚被删；留在列表态 */
      }
    },
    [api],
  );

  useEffect(() => {
    if (!active) {
      setLive("");
      setBusy(false);
      setPendingApprovals([]);
      setResolvedApprovals([]);
      setSteps([]);
      return;
    }
    setLive("");
    setBusy(active.status === "running");
    setPendingApprovals([]);
    setResolvedApprovals([]);
    setSteps([]);
    setStepsSource("live");
    // 任务#2 兜底：信任模式（run_unified）零事件流 → done 后拉账本回放；
    // live 已有步骤数据就不重复拉（steps 非空保留 live 版）。旧后端无端点 → 静默。
    const refreshLedgerSteps = () => {
      void api
        .toolSteps(active.id)
        .then((rows) => {
          setStepsSource(rows.length ? "ledger" : "live");
          setSteps((cur) => (cur.length ? cur : rows));
        })
        .catch(() => {});
    };
    let closed = false;
    void (async () => {
      try {
        const s = await api.getSession(active.id);
        if (closed) return;
        setActive((cur) => (cur && cur.id === s.id ? s : cur));
        setBusy(s.status === "running");
        // 批 3: 打开非 running 会话直接拉账本回放（旧行为只靠 SSE done/error 重放触发,
        // /events 通道静默断连 → 已完会话步骤条永空; refreshLedgerSteps 内 live 优先不覆盖）
        if (s.status !== "running") refreshLedgerSteps();
      } catch {
        /* 会话可能刚被删；留在列表态 */
      }
    })();
    const sink: XlbEventSink = (ev) => {
      lastEventAtRef.current = Date.now(); // 任何事件 = SSE 活着, 对账轮询不用打扰
      if (ev.type === "token") {
        // 真后端的「⏳ 思考中.../继续处理中...」是状态行而非流式片段：覆盖展示；
        // 真正的流式 token（未来）才累计追加。
        const text = (ev as { text?: string }).text ?? "";
        setLive((cur) => {
          if (text.startsWith("⏳")) return text;
          const base = cur.startsWith("⏳") ? "" : cur;
          return base ? `${base}\n\n${text}` : text;
        });
      } else if (ev.type === "done") {
        // 后端已在 messages 落账 → 不追加，对账取服务端版本；
        // 幂等去重兜底：极端时序下重放 done 也不会产生重复气泡。
        setLive("");
        setBusy(false);
        setPendingApprovals([]); // 本轮结束，挂起审批全部失效
        setResolvedApprovals([]); // settled 记录属本轮, 一并清
        refreshLedgerSteps(); // 任务#2: 信任模式无 live 事件 → 账本回放步骤
        void sync(active.id, false); // P2-4: 不重新弹 busy（put(done)→finally 置 idle 的竞态窗口）
        void refresh();
      } else if (ev.type === "error") {
        // 同上：后端把 ❌ 回复 append 进 messages 再发 error 事件，对账即可。
        setLive("");
        setBusy(false);
        setPendingApprovals([]);
        setResolvedApprovals([]);
        refreshLedgerSteps();
        void sync(active.id, false); // P2-4: 同上, 不回弹 busy
        void refresh();
      } else if (ev.type === "stream_end") {
        // P2-5 修（2026-10-28）: 断线重连窗口丢了 done、残留 stream_end 被读到时（后端
        // sse_generator L281 注释场景）, 旧代码只放 busy 不清 live → 流式泡旧文本永久挂在
        // 聊天列。这里清残影 + 对账服务端真值（reassertBusy=false, 与 done 同窗口理由）。
        setLive("");
        setBusy(false);
        refreshLedgerSteps();
        void sync(active.id, false);
        void refresh();
      } else if (ev.type === "approval") {
        // M1 审批：后端挂起一个工具调用 → 挂卡；同 id 重放不产生第二张
        const a = ev as unknown as XlbApprovalReq;
        setPendingApprovals((cur) => upsertApproval(cur, a));
      } else if (ev.type === "tool") {
        // 任务#2 运行步骤：轻引擎 tool 事件（call=进行中 / result=完成, 同 id upsert 不重复）
        const u = normalizeToolStep(ev);
        if (u) {
          setSteps((cur) => upsertToolSteps(cur, u));
          setStepsSource("live");
        }
      }
      // 预留：agent / provider.health 在此分流（协议 XlbSseEventFuture 已定义）
    };
    const close = api.subscribeEvents(
      active.id,
      sink,
      {
        // EventSource 断流后自动重连：Queue 里已消费的事件不会重放 → 立即对账，
        // 把 busy/消息列表拉回服务端事实（后端 status 已回 idle 就不再显示「运行中」）。
        onReconnect: () => {
          void sync(active.id);
          void refresh();
        },
      },
    );
    return () => {
      closed = true;
      close();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active?.id]);

  // SSE 静默断连兜底（2026-10-25 实测：网关掐掉 /events 长连接后 EventSource 可能一直
  // 不重连 → done/tool 事件全丢 → busy 永不清「卡运行中」）：busy 期间每 5s 查一次，
  // 距上次事件/对账 ≥10s 静默才 getSession 对账 —— 服务端 status 回 idle 时 sync 自清 busy。
  // 事件在流动时零轮询；对账往返完成即刷新时钟防连环重复拉。
  useEffect(() => {
    if (!busy || !active) return;
    const sid = active.id;
    const t = setInterval(() => {
      if (!busyReconcileDue(Date.now(), lastEventAtRef.current)) return;
      void sync(sid).then(() => {
        lastEventAtRef.current = Date.now();
        // 走到对账 = live SSE 多半已静默断连丢事件 → 拉会话步库回放步骤
        //（轻引擎在 tool_result 时已落盘; live 已有数据就不覆盖）
        void api
          .toolSteps(sid)
          .then((rows) => {
            setStepsSource(rows.length ? "ledger" : "live");
            setSteps((cur) => (cur.length ? cur : rows));
          })
          .catch(() => {});
      });
    }, 5_000);
    return () => clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [busy, active?.id]);

  // 2026-12-11 撤除: 侧栏只显示机器人行（28936f20）→ 会话嵌套列表移除, 驱动对话行
  // 点击的 `open` / `hideSession` 回调随之成死码（TS6133 未用）, 一并删掉。会话历史走
  // Search History 工具, 不再在侧栏挂对话行。

  // 新会话
  const newSession = useCallback(async () => {
    try {
      // 2026-12-02: 新会话默认真核，见 dispatchProvider 处同款说明。
      const s = await api.createSession({ auto_approve: true });
      // 批 16: 新会话归属「当前展开的 bot」（全收拢 → 内置小雷桶）; 写 localStorage mapping
      const ownerBotId = expandedBotId !== "" ? expandedBotId : XLB_BUILTIN_BOT.id;
      setSessionBotMap((cur) => {
        const next = tagSessionForBot(cur, s.id, ownerBotId);
        saveSessionBotMap(next);
        return next;
      });
      // 批 17 B1: patch 顺带带上 bot（user bot 用 id, 内置桶不传 bot → 后端小雷桶）
      const profile = userBots.find((b) => b.id === ownerBotId);
      const botLabel = profile ? profile.id : "";  // 内置桶 → ""（后端小雷）
      const patchPayload: { model?: string; bot?: string } = {};
      if (profile?.model) patchPayload.model = profile.model;
      if (botLabel) patchPayload.bot = botLabel;
      if (Object.keys(patchPayload).length > 0) {
        try {
          const s2 = await api.patch(s.id, patchPayload);
          setSessions((cur) => cur.map((x) => (x.id === s.id ? { ...x, ...s2 } : x)));
        } catch {
          /* B1: 写入失败 → 降级: 会话保留, bot 绑定未写（后端会话 bot 仍是默认小雷） */
        }
      }
      setSessions((cur) => [s, ...cur.filter((x) => x.id !== s.id)]);
      setActive(s);
      // P1-2 修（2026-10-28）: 面板视图（编排/Pulse/模型）点「新会话」也要回聊天 ——
      // 会话激活了但主区停在面板, 用户看不见新会话
      setView("chat");
    } catch (e) {
      setApiErr(e instanceof Error ? e.message : String(e));
    }
  }, [api, expandedBotId, userBots]);

  /** 2026-12-11 用户现场「点机器人为什么是新建对话，之前的内容怎么没了」：
      点 bot 行应回到该 bot 名下最近一条会话（active + 挂 SSE），而不是永远空态。
      名下无会话（count=0）才退路建一条新会话（归属该 bot，沿用 newSession 口径）。
      会话按 created 倒序取最近一条（listSessions 顺序不保证，壳侧现排）。 */
  const openBotRecent = useCallback(
    async (botId: string) => {
      setView("chat");
      setExpandedBotId(botId);
      const mine = sessionsForBot(sessions, sessionBotMap, botId, aliveBotIds);
      if (mine.length > 0) {
        const recent = [...mine].sort((a, b) => b.created - a.created)[0];
        const full = await api.getSession(recent.id).catch(() => recent);
        setActive(full);
        setSessions((cur) => cur.map((x) => (x.id === full.id ? full : x)));
        return;
      }
      // 名下无会话 → 退路：建一条归属该 bot 的新会话（与 newSession 同款，ownerBotId 显式传 botId）
      try {
        const s = await api.createSession({ auto_approve: true });
        setSessionBotMap((cur) => {
          const next = tagSessionForBot(cur, s.id, botId);
          saveSessionBotMap(next);
          return next;
        });
        const profile = userBots.find((b) => b.id === botId);
        const patchPayload: { model?: string; bot?: string } = {};
        if (profile?.model) patchPayload.model = profile.model;
        if (botId !== XLB_BUILTIN_BOT.id) patchPayload.bot = botId;
        if (Object.keys(patchPayload).length > 0) {
          try {
            const s2 = await api.patch(s.id, patchPayload);
            setSessions((cur) => [s2, ...cur.filter((x) => x.id !== s2.id)]);
          } catch {
            setSessions((cur) => [s, ...cur.filter((x) => x.id !== s.id)]);
          }
        } else {
          setSessions((cur) => [s, ...cur.filter((x) => x.id !== s.id)]);
        }
        setActive(s);
      } catch (e) {
        setApiErr(e instanceof Error ? e.message : String(e));
      }
    },
    [api, sessions, sessionBotMap, aliveBotIds, userBots],
  );

  // ── 2026-10-29 loop 批 16: bot 档案 handler（壳侧 localStorage, 后端零改动） ──
  /** 建 bot：落 userBots + localStorage; 侧栏展开该 bot 行（初始对话列表空态） */
  /** 2026-12-10 第 4 部分 P0: 建 bot = 后端档案家 /api/bots 为主（执行层按档案装配读取源）,
   *  壳侧 localStorage 降为镜像缓存（离线/降级: API 不可达时纯壳侧, 档案面注「未同步」）。
   *  后端 id（uuid）回写壳档案 → 会话归属 s["bot"] 与档案家 id 同源, 装配链路才通。 */
  const createBot = useCallback(
    async (input: XlbNewBotInput) => {
      const perm = input.permission ?? "ask-first";
      let profile: XlbBotProfile;
      try {
        const row = await api.createBot({
          name: input.name.trim(),
          hue: String(input.hue),
          avatar: input.avatar,
          soul: input.systemPrompt,
          model: input.model,
          permission: PERM_TO_BACKEND[perm],
          memory: input.memory,
          computer: input.computer ?? "local",
          cloudBackend: input.cloudBackend,
          machine: input.machine,
        });
        profile = {
          id: row.id,
          name: row.name,
          hue: Number(input.hue),
          avatar: input.avatar,
          systemPrompt: input.systemPrompt?.trim() || undefined,
          model: input.model?.trim() || undefined,
          permission: perm,
          memory: input.memory?.trim() || undefined,
          computer: input.computer ?? "local",
          cloudBackend: input.cloudBackend,
          machine: input.machine,
          synced: true,
          builtin: false,
          createdAt: Date.now(),
        };
      } catch {
        // API 不可达 → 纯壳侧降级（旧方案 A 行为, 档案未同步执行层）
        profile = { ...createBotProfile(input), synced: false };
      }
      setUserBots((cur) => {
        const next = [...cur, profile];
        saveUserBots(next);
        return next;
      });
      setExpandedBotId(profile.id);
      setView("chat");
      setNewBotOpen(false);
    },
    [api],
  );

  /** 改档案（面板 Settings tab; 内置小雷档案面 2026-12-10 起可改 soul/权限/模型 —— 后端档案家） */
  const updateBot = useCallback(
    (botId: string, patch: Partial<Pick<XlbBotProfile, "name" | "hue" | "systemPrompt" | "model" | "permission">>) => {
      setUserBots((cur) => {
        const next = cur.map((b) => (b.id === botId ? { ...b, ...patch } : b));
        saveUserBots(next);
        const updated = next.find((b) => b.id === botId);
        if (updated && (updated.synced || updated.builtin || botId === "xlb")) {
          api.patchBot(botId, botArchiveSyncPayload({ ...XLB_BUILTIN_BOT, ...updated })).catch(() => {
            /* 后端不可达 → 壳侧已存, 档案面注「未同步」 */
          });
        }
        return next;
      });
    },
    [api],
  );

  /** 2026-12-10 第 4 部分 P0: 存某 bot 的长期记忆 MEMORY.md（后端 <id>.memory.md, 执行层注入上限 3000 字） */
  const saveBotMemory = useCallback(
    (botId: string, content: string) => {
      setUserBots((cur) => {
        const next = cur.map((b) => (b.id === botId ? { ...b, memory: content.trim() || undefined } : b));
        saveUserBots(next);
        return next;
      });
      api.setBotMemory(botId, content).catch(() => {
        /* 后端不可达 → 壳侧已存 */
      });
    },
    [api],
  );

  /** 2026-11-25: 「删 bot」改归档（用户拍板: 删除不丢数据, 只是网页版不想要）——
      档案移进 xlb-archived-bots-v1 可恢复; 名下会话经 sessionBotMap（不清）+ sessionsForBot
      按 aliveIds 自动回落小雷桶; 恢复后 aliveBotIds 重新含该 id, 会话自动回挂, 数据零损失。
      内置小雷不在 userBots → find 落空即天然兜底不可归档。 */
  const archiveBot = useCallback((botId: string) => {
    const profile = userBots.find((b) => b.id === botId);
    if (!profile) return;
    setUserBots((cur) => {
      const next = cur.filter((b) => b.id !== botId);
      saveUserBots(next);
      return next;
    });
    setArchivedBots((cur) => {
      const next = [...cur, { profile, archivedAt: Math.floor(Date.now() / 1000) }];
      saveArchivedBots(next);
      return next;
    });
    setExpandedBotId((cur) => (cur === botId ? XLB_BUILTIN_BOT.id : cur));
    // 2026-12-10 第 4 部分: 同步后端档案家归档（失败静默 — 壳侧归档已成立）
    api.archiveBot(botId).catch(() => { /* 后端不可达/非同步档案 → 静默 */ });
  }, [userBots, api]);

  /** 恢复归档 bot：档案写回 xlb-bots-v1（撞 id 时活档案优先, 归档条目丢弃不覆盖） */
  const restoreArchivedBot = useCallback((botId: string) => {
    const entry = archivedBots.find((e) => e.profile.id === botId);
    if (!entry) return;
    setArchivedBots((cur) => {
      const next = cur.filter((e) => e.profile.id !== botId);
      saveArchivedBots(next);
      return next;
    });
    setUserBots((bots) => {
      if (bots.some((b) => b.id === entry.profile.id)) return bots;
      const added = [...bots, entry.profile];
      saveUserBots(added);
      return added;
    });
    setExpandedBotId(entry.profile.id);
    // 2026-12-10 第 4 部分: 同步后端档案家恢复（失败静默）
    api.restoreBot(entry.profile.id).catch(() => { /* 后端不可达 → 静默 */ });
  }, [archivedBots, api]);

  /** 彻底删除归档档案：仅丢 localStorage 档案（会话本体在后端 ui_sessions.json/ledger, 永远不碰） */
  const removeArchivedBot = useCallback((botId: string) => {
    setArchivedBots((cur) => {
      const next = cur.filter((e) => e.profile.id !== botId);
      saveArchivedBots(next);
      return next;
    });
  }, []);

  /** 批 16: 当前 active 会话归属的 bot（未打标 / 指向已删 bot → 回落内置小雷）——顶栏 pill + bot 面板跟着它走 */
  const activeOwnerBot = (() => {
    if (!active) return XLB_BUILTIN_BOT;
    const owner = sessionBotMap[active.id];
    if (owner && owner !== XLB_BUILTIN_BOT.id && aliveBotIds.includes(owner)) {
      return userBots.find((b) => b.id === owner) ?? XLB_BUILTIN_BOT;
    }
    return XLB_BUILTIN_BOT;
  })();
  /** 批 16: 面板「归属对话」计数 = active 会话归属 bot 名下会话数（2026-11-25: 隐藏的不计入） */
  const ownedSessionCount = sessionsForBot(visibleList, sessionBotMap, activeOwnerBot.id, aliveBotIds).length;
  // 侧栏仅显示机器人行，不嵌套会话列表（会话历史走 Search History 工具）。
  // expandedBotId 仅作为新会话归属的默认 bot，不再驱动侧栏展开。

  // 发送
  const uploadFiles = useCallback(async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    for (const file of Array.from(files)) {
      try {
        const r = await api.uploadAttachment(file);
        setAttachments((cur) => [...cur, { name: r.filename, path: r.file_path, size: r.file_size }]);
      } catch (e) {
        setApiErr(e instanceof Error ? e.message : String(e));
      }
    }
  }, [api]);

  const send = useCallback(async () => {
    // 附件路径拼进消息（agent 有 read_file 工具可读）；无文本但有附件也允许发
    const attachmentNote = attachments.length > 0
      ? "\n\n[附件]\n" + attachments.map((a) => `- ${a.name}: ${a.path}`).join("\n")
      : "";
    const text = input.trim() + attachmentNote;
    if (!text.trim() || !active || busy) return;
    const prev = active; // P2-3 修（2026-10-28）: 发送失败回滚乐观更新用
    setInput("");
    setAttachments([]);
    const sid = active.id;
    const optimistic: XlbSession = { ...active, status: "running", messages: [...active.messages, { role: "user", content: text }] };
    setActive(optimistic);
    setSessions((cur) => cur.map((s) => (s.id === sid ? optimistic : s)));
    setSteps([]); // 任务#2: 新一轮开始，上轮步骤条清掉（optimistic setActive 不重跑 active 切换 effect）
    setBusy(true);
    lastEventAtRef.current = Date.now(); // 静默对账窗口从发送时刻起算
    try {
      await api.sendChat(sid, text, /^\s*\//.test(text)); // `/cmd` 形式 → slash 标记, 后端 headless 分派
    } catch (e) {
      setBusy(false);
      setApiErr(e instanceof Error ? e.message : String(e));
      // POST 失败（409 正在运行 / 网络）: 假 user 泡没落库, 回滚乐观更新 + 还输入 ——
      // 否则气泡静默悬置, 下次 sync 服务端真值覆盖时凭空消失
      setInput(input);
      setAttachments(attachments);
      setActive(prev);
      setSessions((cur) => cur.map((s2) => (s2.id === sid ? prev : s2)));
    }
  }, [api, active, busy, input, attachments]);

  const stop = useCallback(async () => {
    if (!active) return;
    try {
      await api.stop(active.id);
      setBusy(false);
    } catch (e) {
      setApiErr(e instanceof Error ? e.message : String(e));
    }
  }, [api, active]);

  // 重新生成最后一条回复（后端截断到最后一条 user 消息再跑一遍）
  const regenerate = useCallback(async () => {
    if (!active || busy) return;
    lastEventAtRef.current = Date.now(); // 重跑也是新一轮, 静默窗口从此刻起算
    setBusy(true);
    setLive("");
    setSteps([]);
    try {
      await api.regenerate(active.id);
    } catch (e) {
      setBusy(false);
      setApiErr(e instanceof Error ? e.message : String(e));
    }
  }, [api, active, busy]);

  // 审批决定：POST /approve 后本地摘卡（乐观；后端 approval 事件重放会被 upsert 去重）
  // 2026-10-26 批 2: 已决卡留在场作 settled 单行降级（resolvedApprovals, 本轮 done/error 清）
  const decide = useCallback(
    async (id: string, decision: "allow" | "deny") => {
      if (!active) return;
      const sid = active.id;
      try {
        await api.approve(sid, { tool_call_id: id, decision });
        const req = pendingApprovals.find((x) => x.id === id);
        setPendingApprovals((cur) => cur.filter((x) => x.id !== id));
        if (req) setResolvedApprovals((cur) => [{ req, decision }, ...cur].slice(0, 5));
      } catch (e) {
        setApiErr(e instanceof Error ? e.message : String(e));
      }
    },
    [api, active, pendingApprovals],
  );

  // 会话级设置（后端 /patch）：模型覆盖 / 自动批准工具
  const patchActive = useCallback(
    async (req: Partial<{ model: string; auto_approve: boolean }>) => {
      if (!active) return;
      const sid = active.id;
      try {
        const s = await api.patch(sid, req);
        setActive((cur) => (cur && cur.id === sid ? { ...cur, ...s, id: sid } : cur));
        setSessions((cur) => cur.map((x) => (x.id === sid ? { ...x, ...s, id: sid } : x)));
      } catch (e) {
        setApiErr(e instanceof Error ? e.message : String(e));
      }
    },
    [api, active],
  );

  // 2026-10-27 loop 批 5: 顶栏 OMB 模型 chip 供数 —— mount 即拉一次 provider 目录
  // （chip 下拉列可用 provider 行; providers 视图 loadView 仍各自重拉, 互不影响;
  //   旧 modelDraft/commitModel 自由输入行随 PILL 一并迁入 XlbModelChip 内）
  useEffect(() => {
    void api.listProviders().then((r) => setProviderRows(r.providers)).catch(() => {});
  }, [api]);

  const messages: XlbMessage[] = active?.messages ?? [];

  // 2026-10-26 批 D: 滚动容器换成 OMB GlassScroller（listRef 变外框）→ 滚内层 .glass-scroller
  useEffect(() => {
    const scroller = listRef.current?.querySelector<HTMLElement>(".glass-scroller");
    scroller?.scrollTo({ top: scroller.scrollHeight });
  }, [messages.length, live]);

  // mascot 三态: busy=LLM 打字态 / 庆祝窗口=刚完成开心态 / 否则 idle 待机（error/stop 不庆祝, 直接回 idle）

  return (
    <div className="xlb-app" style={{ position: "fixed", inset: 0, display: "grid", gridTemplateRows: "auto 1fr", height: "100dvh" }}>
      {/* ── 顶栏（2026-10-26 批 4: glass-bar 玻璃条, styles.css L1121; ::before 玻璃层需要定位父级）
           2026-10-27 loop 批 5: OMB 化三栏 grid（5199 主列 chathead: 左 M0·base / 中身份 pill /
           右簇左对齐收起）; 中列身份 pill 皮 = OMB L中列 chip（bot 头像位 → XlbBotAvatar 22px
           数字人图, 跟 active 会话归属 bot 走; 会话改名钮不留 —— XlbSessionPatchReq 无 title 字段,
           皮对齐 ≠ 后端照搬） ── */}
      <header
        className="glass-bar"
        style={{
          position: "relative",
          display: "grid",
          gridTemplateColumns: "minmax(0,1fr) auto minmax(0,1fr)",
          alignItems: "center",
          gap: 10,
          padding: "10px 14px",
          borderBottom: "1px solid var(--color-hairline)",
        }}
      >
        <div style={{ justifySelf: "flex-start", display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
          <span style={{ fontSize: 12, color: "var(--color-ink-tertiary)", fontFamily: "ui-monospace, monospace" }}>M0 · {xlbApiBase() || "同源"}</span>
        </div>
        {/* 中列身份 pill（OMB ModelPicker 同区语义: bot 身份 + 模型钮; 壳自有文案「小雷版 Agent」）
            2026-10-28 loop 批 14: mascot+名 段 → data-xlb-bot-pill 按钮, 点开小雷 bot 信息侧滑面板
            （XlbBotPanel, OMB bot-panel 皮源; 只上壳有后端的项）;
            XlbModelChip 留原位 —— 独立按钮, 不做 button 套 button */}
        <div
          className="flex min-w-0 items-center gap-2 rounded-full border border-hairline/40 bg-control/60 py-0.5 pr-1 text-ink"
          style={{ maxWidth: 320 }}
        >
          <button
            type="button"
            data-xlb-bot-pill
            aria-expanded={botPanelOpen}
            title={`${activeOwnerBot.name} bot 信息面板`}
            onClick={() => setBotPanelOpen((v) => !v)}
            className="flex min-w-0 items-center gap-2 rounded-full py-0.5 pl-1.5 pr-1 text-ink transition-colors hover:bg-raised/50"
          >
            <XlbBotAvatar profile={activeOwnerBot} size={22} className="shrink-0" />
            <span className="min-w-0 truncate text-[14px] font-semibold text-ink">
              {activeOwnerBot.builtin ? "小雷版 Agent" : activeOwnerBot.name}
            </span>
          </button>
          <XlbModelChip
            model={active && active.model && active.model !== "default" ? active.model : globalModel.display}
            providers={providerRows}
            busy={busy}
            hasSession={!!active}
            onCommit={(m) => {
              // 2026-12-06 P0: 切模型走统一入口（~/.xiaolei/model_selection.json + app_config），
              // 与 CLI /model 同口径；会话级 model 同步 patch（覆盖用）。
              void api.setXlbModelSelection(m || "default")
                .then((r) => setGlobalModel(r))
                .catch(() => {});
              void patchActive({ model: m || "default" });
            }}
          />
        </div>
        <div style={{ justifySelf: "flex-end", display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap", justifyContent: "flex-end" }}>
          {/* 任务#4 美学升级：裸 select → 白嫖 OMB SkinPicker 的 9 皮 swatch dropdown */}
          <SkinPickerPanel />
          {/* 设计样张（独立页 xlb-preview.html: 9 皮全量 + DAG 真实账本, 同网关源） */}
          <button
            type="button"
            title="打开设计样张（独立页）"
            onClick={() => { window.open("/xlb-preview.html", "_blank"); }}
            style={{ fontSize: 12, color: "var(--color-ink-tertiary)", background: "none", border: "1px solid var(--color-hairline)", borderRadius: 6, padding: "3px 8px", cursor: "pointer" }}
          >
            样张
          </button>
          {active && (
            <label
              style={{
                display: "flex",
                alignItems: "center",
                gap: 4,
                fontSize: 12,
                color: "var(--color-ink-tertiary)",
                cursor: "pointer",
                userSelect: "none",
              }}
              title="自动批准工具调用（后端 auto_approve）"
            >
              <input
                type="checkbox"
                checked={active.auto_approve}
                onChange={(e) => void patchActive({ auto_approve: e.target.checked })}
                style={{ accentColor: "var(--color-accent)", margin: 0 }}
              />
              自动批准
            </label>
          )}
          {/* 2026-10-26 批 C: ⌘K 全量命令面板按钮（可执行项壳内跑, REPL-only 项复制去 CLI 端; 与聊天框内联 `/` 快挑菜单并存） */}
          <button
            type="button"
            title="命令面板（⌘K）— 全量 CLI 目录"
            onClick={() => setPaletteOpen((v) => !v)}
            style={{
              fontSize: 12,
              color: paletteOpen ? "var(--color-accent-ink)" : "var(--color-ink-secondary)",
              background: paletteOpen ? "var(--color-accent)" : "var(--color-inset)",
              border: "1px solid var(--color-hairline)",
              borderRadius: 6,
              padding: "3px 9px",
              cursor: "pointer",
            }}
          >
            ⌘K 命令
          </button>
          <ProviderHealthChip data={health} />
          {active && (
            <button
              onClick={() => setActivityOpen((v) => !v)}
              title="展开/收起子代理活动（后台 task/orchestrate 在飞时可见）"
              style={{
                fontSize: 12,
                color: activityOpen ? "var(--color-accent-ink)" : "var(--color-ink-secondary)",
                background: activityOpen ? "var(--color-accent)" : "var(--color-inset)",
                border: "1px solid var(--color-hairline)",
                borderRadius: 6,
                padding: "3px 9px",
                cursor: "pointer",
              }}
            >
              活动{agents.length > 0 ? ` · ${agents.length}` : ""}
            </button>
          )}
          <span
            style={{
              fontSize: 12,
              color: busy ? "var(--color-accent)" : "var(--color-ink-tertiary)",
              border: `1px solid ${busy ? "var(--color-accent)" : "var(--color-hairline)"}`,
              borderRadius: 999,
              padding: "2px 10px",
            }}
          >
            {busy ? "运行中…" : "就绪"}
          </span>
        </div>
      </header>

      {/* 2026-10-26 批 C: 全量 CLI 命令目录面板（玻璃模态, ⌘K 全局键 / 顶栏按钮; 数据 = ui-commands-catalog 单源 CLI） */}
      <XlbCommandPalette
        api={api}
        activeSid={active?.id ?? null}
        open={paletteOpen}
        onOpenChange={setPaletteOpen}
        onPrefill={(t) => {
          // 2026-10-26 批 C: ⚡ LLM 任务行 → 切回会话视图 + 预填 "/name " + 聚焦输入框
          setView("chat");
          setInput(t);
          requestAnimationFrame(() => composerRef.current?.focus());
        }}
      />

      {/* 2026-10-26 任务#24: Apps 玻璃面板（OMB PluginsPanel 骨架; 数据 = listPlugins + listMcp 只读; 连接/断开走 CLI /mcp） */}
      <XlbAppsPanel api={api} open={apps !== null} surface={apps ?? "plugins"} onSurface={(s) => setApps(s)} onClose={() => setApps(null)} />

      {/* 2026-10-29 loop 批 16: 新建机器人对话框（＋ 菜单「新建机器人」项开; OMB CompanionNewBotDialog 简化卡皮;
          onCreate 落 userBots + localStorage, 侧栏展开该 bot 行） */}
      <XlbNewBotDialog
        open={newBotOpen}
        providers={providerRows}
        onClose={() => setNewBotOpen(false)}
        onCreate={(input) => createBot(input)}
      />

      <div style={{ display: "flex", minHeight: 0, flex: 1, minWidth: 0 }}>
        {/* ── 侧栏（2026-10-27 loop 批 6: OMB 化 —— 48px 竖排 rail 撤除, 视图行并入侧栏「面板」分组;
            2026-10-28 loop 批 15: 「面板」组撤除收进 ＋ 菜单 → 侧栏 = 小雷 bot 行（OMB simpleRow 皮）
            + 其下对话列表（常驻）; 顶行 ＋ 钮（批 11 皮）; 底用户行 OMB 卡片皮;
            data-tour 锚点 xlb-rail-* 作废 → xlb-bot-row / xlb-plus-menu / xlb-menu-*（onboarding 批 15 迁 3 步）） ── */}
        <aside style={{ width: sidebarCollapsed ? 52 : 320, flexShrink: 0, borderRight: "1px solid var(--color-hairline)", display: "flex", flexDirection: "column", minHeight: 0, overflowY: "auto", background: "var(--color-panel)", transition: "width 0.15s ease" }}>
          {/* 2026-10-27 loop 批 6: 顶行 ＋ 钮（批 11: 5199 OMB advanced 钮皮 size-8 rounded-md 透明）;
              旧 46px 方块 XlbPlusMenu 触发钮 → xlb-new-menu 内同款皮。
              批 8: 左端补 OMB sidebar 顶行假红绿灯三圆点（macOS 窗口装饰皮, 纯装饰）。
              批 12: 右端补 5199 OMB advanced 顶行 □/〰 两钮（PanelLeftClose/Activity 17 + size-8 rounded-md 透明;
              壳无侧栏折叠/关注后端 → aria-hidden 纯装饰 span, 不接功能; 样子对齐 5199 由用户拍板, 覆盖批 8 记案）
              2026-11-25 用户反馈「折叠按钮 + 旁边按钮没法用」：□ 接折叠/展开（sidebarCollapsed），
              〰 接子代理活动抽屉（activityOpen, 与顶栏「活动」钮同一状态）。 */}
          {sidebarCollapsed ? (
            <div className="flex items-center" style={{ margin: "12px 0 0", flexDirection: "column", gap: 8 }}>
              <button
                type="button"
                onClick={() => setSidebarCollapsed(false)}
                aria-label="展开侧栏"
                title="展开侧栏"
                className="flex size-8 items-center justify-center rounded-md text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
                style={{ border: "none", background: "transparent", cursor: "pointer" }}
              >
                <PanelLeftOpen size={18} />
              </button>
            </div>
          ) : (
            <>
          <div className="flex items-center" style={{ margin: "12px 12px 0" }}>
            <div aria-hidden="true" style={{ display: "flex", gap: 6 }} className="xlb-rail-dots">
              <span className="size-3 rounded-full bg-[#ff5f57]" />
              <span className="size-3 rounded-full bg-[#febc2e]" />
              <span className="size-3 rounded-full bg-[#28c840]" />
            </div>
            <div style={{ flex: 1 }} />
            {/* 批 12: 5199 OMB advanced 顶行三钮（□ PanelLeftClose / 〰 Activity, OMB Sidebar L1834-1866 钮皮:
                size-8 rounded-md 透明 hover:bg-raised text-ink-secondary + 图标 17; ＋ 保持真按钮） */}
            <div className="flex items-center gap-0.5">
              <button
                type="button"
                onClick={() => setSidebarCollapsed(true)}
                aria-label="折叠侧栏"
                title="折叠侧栏"
                className="flex size-8 items-center justify-center rounded-md text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
                style={{ border: "none", background: "transparent", cursor: "pointer" }}
              >
                <PanelLeftClose size={17} />
              </button>
              <button
                type="button"
                onClick={() => setActivityOpen((v) => !v)}
                aria-label="子代理活动"
                title="展开/收起子代理活动（后台 task/orchestrate 在飞时可见）"
                className="flex size-8 items-center justify-center rounded-md transition-colors hover:bg-raised hover:text-ink"
                style={{ border: "none", background: "transparent", cursor: "pointer", color: activityOpen ? "var(--color-accent-ink)" : "var(--color-ink-secondary)" }}
              >
                <Activity size={17} strokeWidth={2} />
              </button>
            <XlbPlusMenu
              open={plusOpen}
              onOpenChange={setPlusOpen}
              triggerDataTour="xlb-plus-menu"
              items={[
                {
                  key: "new-session",
                  icon: <MessageSquare size={15} aria-hidden="true" />,
                  label: "新会话",
                  onSelect: () => void newSession(),
                },
                // 2026-10-31 用户拍板: 「上面菜单没有 会话 群，点不到」——「会话」项重新单列回 ＋ 菜单
                // （批 15 曾以「会话 = 侧栏 bot 行」为由撤除; 撤掉后用户找不到入口, 现补回）:
                // 点 = 回 chat 视图 + 展开内置小雷行（嵌套会话列表在 bot 行下, 见「会话嵌套 bot 行」）
                {
                  key: "sessions",
                  icon: <MessagesSquare size={15} aria-hidden="true" />,
                  label: "会话",
                  dataTour: "xlb-menu-sessions",
                  onSelect: () => {
                    setView("chat");
                    setExpandedBotId(XLB_BUILTIN_BOT.id);
                  },
                },
                // 2026-10-29 loop 批 16: OMB 5199 ＋ 菜单「新建机器人」项（用户批 15 批评缺口, 方案 A 补上）——
                // 真开 XlbNewBotDialog（壳侧档案, 非装饰）; 会话归属 mapping 挂当前展开 bot
                {
                  key: "new-bot",
                  icon: <Bot size={15} aria-hidden="true" />,
                  label: "新建机器人",
                  dataTour: "xlb-menu-new-bot",
                  onSelect: () => setNewBotOpen(true),
                },
                {
                  key: "commands",
                  icon: <Command size={15} aria-hidden="true" />,
                  label: "命令面板",
                  hint: "⌘K",
                  onSelect: () => setPaletteOpen(true),
                },
                {
                  key: "apps",
                  icon: <Puzzle size={15} aria-hidden="true" />,
                  label: "Apps 面板（插件 & MCP）",
                  dataTour: "xlb-menu-apps",
                  onSelect: () => setApps("plugins"),
                },
                // 2026-10-28 loop 批 15: 侧栏「面板」组 8 视图行撤除 → 收进 ＋ 菜单（全有后端, 真开对应视图;
                // 「会话」项 = 侧栏小雷 bot 行, 菜单不再单列; onboarding 锚点 xlb-rail-* 作废 → xlb-menu-*。
                // 2026-10-31 语义换防: 「会话」重新单列（key="sessions", 用户「菜单点不到」现场拍板）, 视图组不动
                // （「群」在视图组, dataTour xlb-menu-group）
                ...VIEWS.filter((v) => v.id !== "chat").map((v) => {
                  const Icon = v.icon;
                  return {
                    key: v.id,
                    icon: <Icon size={15} aria-hidden="true" />,
                    label: v.label,
                    divider: v.id === "plaza",
                    dataTour: `xlb-menu-${v.id}`,
                    onSelect: () => setView(v.id),
                  };
                }),
              ]}
            />
            </div>
          </div>
          {/* 错误态 OMB 告警盒皮（2026-10-27 loop 批 2: 5199 告警框 rounded-xl border-danger/40 bg-danger/10
              + ⟳ 重试 pill → 重拉会话列表; 旧 ⚠️ 纯文本卡撤除, animate-pop-in 入场保留） */}
          {apiErr && (
            <div
              data-xlb-apierr-card
              className="animate-pop-in mx-3 mb-2 rounded-xl border border-danger/40 bg-danger/10 px-3 py-2"
            >
              <div className="flex items-start gap-1.5 text-[12px] leading-5 text-danger">
                <span aria-hidden="true">⚠️</span>
                <span className="min-w-0 flex-1">{apiErr}</span>
              </div>
              <button
                type="button"
                onClick={() => void refresh()}
                data-xlb-apierr-retry
                title="重试拉取会话列表"
                className="mt-1.5 inline-flex items-center gap-1 rounded-full border border-danger/40 bg-raised/60 px-2.5 py-1 text-[12px] text-danger transition-colors hover:bg-raised"
              >
                <RefreshCw size={12} aria-hidden="true" />
                重试
              </button>
            </div>
          )}
          {/* 2026-11-25: 已归档机器人常驻区（同已隐藏会话区口径: 可折叠 + N=0 整区不显;
              入口 = bot 行 hover ⋯ 菜单「归档机器人」; 行内「恢复」/「彻底删除」两步 arming;
              档案在壳侧 xlb-archived-bots-v1, 会话本体在后端全程未删, 恢复自动回挂） */}
          {archivedBots.length > 0 && (
            <div data-xlb-archived-bots style={{ padding: "6px 10px 2px" }}>
              <button
                type="button"
                data-xlb-archived-bots-toggle
                aria-expanded={archivedBotsSectionOpen}
                onClick={() => setArchivedBotsSectionOpen((v) => !v)}
                className="flex w-full items-center gap-1.5 px-1 py-0.5 text-left"
                style={{ border: "none", background: "transparent", cursor: "pointer" }}
              >
                <Archive size={12} aria-hidden="true" className="text-ink-tertiary" />
                <span className="text-[11px] font-medium text-ink-tertiary">已归档机器人 ({archivedBots.length})</span>
                {archivedBotsSectionOpen ? (
                  <ChevronDown size={12} aria-hidden="true" className="ml-auto text-ink-tertiary" />
                ) : (
                  <ChevronRight size={12} aria-hidden="true" className="ml-auto text-ink-tertiary" />
                )}
              </button>
              {archivedBotsSectionOpen &&
                archivedBots.map((entry) => (
                  <XlbArchivedBotRow
                    key={entry.profile.id}
                    entry={entry}
                    onRestore={() => restoreArchivedBot(entry.profile.id)}
                    onRemove={() => removeArchivedBot(entry.profile.id)}
                  />
                ))}
            </div>
          )}
          {/* 2026-12-10 用户拍板「侧栏只显示机器人」: bot 区整体可滚，不再嵌套会话列表（会话历史走 Search History 工具）
              2026-12-11: bot 行换 XlbBotRow（点击=回该 bot 最近会话而非新建; 行尾 ⋯ 菜单可删机器人） */}
          <div style={{ overflowY: "auto", padding: "8px 8px 0" }}>
            {allBots.map((b, i) => {
              const count = sessionsForBot(visibleList, sessionBotMap, b.id, aliveBotIds).length;
              return (
                <div key={b.id}>
                  <XlbBotRow
                    b={b}
                    i={i}
                    count={count}
                    busy={busy}
                    isActive={active !== null && activeOwnerBot.id === b.id}
                    onOpen={() => openBotRecent(b.id)}
                    onArchive={archiveBot}
                  />
                </div>
              );
            })}
          </div>
          {/* BOT 大圈 P0（2026-10-31 用户拍板「上面是机器人，下面是群聊」）: 群区钉在 bot 滚动区下方 ——
              数据源 = 壳级 groups（refresh 首屏拉 + 群视图建/删后 onGroupsChanged 回刷）；
              点群行 = 开群视图并跳该群（selectedGid）, ＋ = createNonce 自动开建群表单 */}
          <div style={{ padding: "8px 8px 4px", borderTop: "1px solid var(--color-hairline)" }}>
            <div style={{ display: "flex", alignItems: "center", gap: 4, padding: "0 8px 4px" }}>
              <span style={{ fontSize: 12, fontWeight: 700, color: "var(--color-ink-tertiary)" }}>
                群{groups.length > 0 ? ` · ${groups.length}` : ""}
              </span>
              <div style={{ flex: 1 }} />
              <button
                type="button"
                data-xlb-new-group
                aria-label="新建群"
                title="新建群"
                onClick={() => {
                  setGroupSel("");
                  setGroupCreateNonce((n) => n + 1);
                  setView("group");
                }}
                className="flex size-6 items-center justify-center rounded-md text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
                style={{ border: "none", background: "transparent", cursor: "pointer" }}
              >
                <Plus size={13} />
              </button>
            </div>
            {groups.map((g) => {
              const isSel = view === "group" && groupSel === g.gid;
              return (
                <XlbGroupRow
                  key={g.gid}
                  g={g}
                  isSel={isSel}
                  onOpen={() => {
                    setGroupSel(g.gid);
                    setView("group");
                  }}
                  onDelete={(gid) => void deleteGroupFromSidebar(gid)}
                />
              );
            })}
          </div>
          {/* 2026-10-31: 旧「独立会话滚动块」撤除 —— 会话已嵌套进展开 bot 行下（上方 bot 区,
              data-xlb-session-row 皮不变）, 本位置让给群区钉底 */}
          {/* 2026-10-27 loop 批 1 → 批 6: 底用户行升级 OMB 卡片皮（SidebarProfileMenu L415-430: min-h-[46px] rounded-xl px-3 py-2
              + hover:bg-raised/50; 头像 = OMB InitialsAvatar 皮: 28px 圆 bg-raised ink-secondary, fontSize=28*0.38≈11）
              2026-10-28 loop 批 11: 撤 m-2（OMB 皮无 margin, 5199 实测 mtop=0, 行贴侧栏底）
              批 12: 5199 OMB user 行容器（Sidebar L2143: flex items-center gap-1 + mt-3 上间距, 卡片 min-w-0 flex-1）
              + 右端拼图钮（OMB SidebarAppsButton L76-79 皮: 46px rounded-xl Puzzle 18; 壳功能接线 = 真开 Apps 面板,
              与面板组 apps 行同源 setApps/aria-pressed） */}
          <div className="flex items-center gap-1" style={{ marginTop: 8 }}>
            <div data-xlb-user-row className="flex min-h-[46px] min-w-0 flex-1 items-center gap-3 rounded-xl px-3 py-2 transition-colors hover:bg-raised/50">
              <span
                aria-hidden="true"
                className="flex size-7 shrink-0 items-center justify-center rounded-full bg-raised font-medium text-ink-secondary"
                style={{ fontSize: 11 }}
              >
                雷
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate text-[13px] font-medium leading-4 text-ink">小雷</span>
                <span className="block truncate text-[11px] leading-4 text-ink-tertiary">本地 Agent · 8001</span>
              </span>
            </div>
            <button
              type="button"
              title="Apps 面板（插件 与 MCP 服务器）"
              aria-label="Apps 面板"
              data-xlb-apps-edge
              aria-pressed={apps !== null}
              onClick={() => setApps(apps === null ? "plugins" : null)}
              className={"flex size-[46px] shrink-0 items-center justify-center rounded-xl transition-colors " + (apps === null ? "text-ink-secondary hover:bg-raised/50 hover:text-ink" : "bg-raised text-accent")}
            >
              <Puzzle size={18} aria-hidden="true" />
            </button>
          </div>
            </>
          )}
        </aside>

        {/* 批 6: 侧栏常驻（非 chat 视图也见）；主区按视图切换 —— 2026-10-27 */}
        {view === "chat" ? (
          <main style={{ display: "flex", flexDirection: "column", minHeight: 0, flex: 1, minWidth: 0, background: "var(--color-app)" }}>
          {/* M1.7 子代理活动抽屉（顶栏「活动」按钮开合；busy 期间 3s 轮询薄路由） */}
          {active && activityOpen && (
            <AgentActivity agents={agents} loading={false} />
          )}
          {/* 2026-10-26 批 D: OMB 质感聊天列 — GlassScroller 玻璃滚动层 + chat-column 居中列
              + 23px 圆角气泡 + 跨天分隔（XlbDayDivider, 有 ts 才算）+ tabular-nums 时间戳
              + hover MessageActions（复制 / 引用回复, 抄 OMB 显隐状态机） */}
          <div ref={listRef} style={{ flex: 1, minWidth: 0, minHeight: 0 }}>
            <GlassScroller className="px-5">
              <div className="chat-column" style={{ display: "flex", flexDirection: "column", gap: 14, padding: "16px 0 20px" }}>
                {!active && (
                  /* 2026-12-06 空态丰满化: 旧 EmptyState（Inbox 图标 + 两行灰字）撤 →
                     小雷数字人主场（XlbBotAvatar 96px 圆形, 与 user bot 同图; 2026-12-11 形象统一:
                     动画 Maus + 柔光晕撤）+ 主标题 + 双 CTA（P0-2 口径,
                     CTA 接真 handler: 新会话 = newSession() 真建 / 新机器人 = 建 bot 对话框） */
                  <div
                    data-xlb-empty-hero
                    style={{
                      margin: "auto",
                      display: "flex",
                      flexDirection: "column",
                      alignItems: "center",
                      gap: 12,
                      padding: "24px 20px",
                      maxWidth: 460,
                    }}
                  >
                    <XlbBotAvatar profile={XLB_BUILTIN_BOT} size={96} className="rounded-full" />
                    <div style={{ fontSize: 17, fontWeight: 600, color: "var(--color-ink)" }}>
                      {visibleList.length === 0 ? "还没有会话，先开一个吧" : "选一个会话，或新开一个"}
                    </div>
                    <div
                      style={{
                        fontSize: 13,
                        color: "var(--color-ink-secondary)",
                        textAlign: "center",
                        lineHeight: 1.7,
                      }}
                    >
                      小雷在等你。
                      <br />
                      也可以点侧栏「＋」菜单：新会话 / 新建机器人 / 命令面板…
                    </div>
                    <div style={{ display: "flex", gap: 10, marginTop: 4 }}>
                      <button
                        data-xlb-empty-new-session
                        onClick={() => void newSession()}
                        className="rounded-full bg-accent px-4 py-2 text-[13px] font-medium text-accent-ink transition-opacity hover:opacity-90"
                        style={{ border: "none", cursor: "pointer" }}
                      >
                        ＋ 新建会话
                      </button>
                      <button
                        data-xlb-empty-new-bot
                        onClick={() => setNewBotOpen(true)}
                        className="rounded-full border border-hairline bg-menu px-4 py-2 text-[13px] font-medium text-ink transition-colors hover:bg-raised"
                        style={{ cursor: "pointer" }}
                      >
                        新建机器人
                      </button>
                    </div>
                  </div>
                )}
                {active &&
                  messages.map((m, i) => {
                    const user = m.role === "user";
                    // 批 3: 后端固定警告（session_adapter L1228「⚠️ 本轮无最终答复…」）→ OMB 告警玻璃卡
                    //   （⚠ + 文案 + 「重试」pill = 复用 composer regenerate, 语义=截断到最后一条 user 消息重跑）;
                    //   pill 只在它是会话最后一条时出（更早的警告点它重跑的是「最后一轮」, 语义错位）
                    const isWarn = !user && m.content.startsWith("⚠️ 本轮无最终答复");
                    const prevTs = i > 0 ? messages[i - 1].ts : undefined;
                    const showDay = m.ts != null && (prevTs == null || dayKey(prevTs) !== dayKey(m.ts));
                    if (isWarn) {
                      return (
                        <div key={i}>
                          {showDay && <XlbDayDivider ts={m.ts!} />}
                          <div
                            data-message-row
                            data-xlb-warn-card
                            className="animate-msg-in"
                            style={{ display: "flex", alignItems: "flex-end", justifyContent: "flex-start", gap: 8 }}
                          >
                            <div
                              className="rounded-xl border border-danger/40 bg-danger/10 px-3 py-2"
                              style={{ maxWidth: "var(--chat-bubble-max)" }}
                            >
                              <div className="flex items-start gap-1.5 text-[12px] leading-5 text-danger">
                                <span aria-hidden="true">⚠</span>
                                <span className="min-w-0 flex-1">{m.content.replace(/^⚠️\s*/, "")}</span>
                              </div>
                              {i === messages.length - 1 && (
                                <button
                                  type="button"
                                  data-xlb-warn-retry
                                  onClick={() => void regenerate()}
                                  disabled={busy}
                                  title="重试（截断到最后一条用户消息再跑一遍）"
                                  className="mt-1.5 inline-flex items-center gap-1 rounded-full border border-danger/40 bg-raised/60 px-2.5 py-1 text-[12px] text-danger transition-colors hover:bg-raised disabled:opacity-50"
                                >
                                  <RefreshCw size={12} aria-hidden="true" />
                                  重试
                                </button>
                              )}
                            </div>
                            {m.ts != null && (
                              <span className="tabular-nums text-[11px] text-ink-tertiary select-none" style={{ paddingBottom: 2 }}>
                                {timeLabel(m.ts)}
                              </span>
                            )}
                          </div>
                        </div>
                      );
                    }
                    return (
                      <div key={i}>
                        {showDay && <XlbDayDivider ts={m.ts!} />}
                        <div
                          data-message-row
                          className="animate-msg-in"
                          style={{
                            display: "flex",
                            alignItems: "flex-end",
                            justifyContent: user ? "flex-end" : "flex-start",
                            gap: 8,
                          }}
                        >
                          <div
                            className="rounded-2xl"
                            style={{
                              maxWidth: "var(--chat-bubble-max)",
                              background: user ? "var(--color-bubble-user)" : "var(--color-card)",
                              color: user ? "var(--color-bubble-user-ink)" : "var(--color-ink)",
                              padding: "10px 16px",
                              fontSize: 15,
                              lineHeight: 1.6,
                              overflowWrap: "anywhere",
                            }}
                          >
                            {user ? <div style={{ whiteSpace: "pre-wrap" }}>{m.content}</div> : <ChatMarkdown text={m.content} />}
                          </div>
                          <div style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 0 }}>
                            {m.ts != null && (
                              <span className="tabular-nums text-[11px] text-ink-tertiary select-none" style={{ paddingBottom: 2 }}>
                                {timeLabel(m.ts)}
                              </span>
                            )}
                            <MessageActions side={user ? "user" : "bot"}>
                              <button
                                type="button"
                                title="复制消息"
                                aria-label="复制消息"
                                onClick={() => void copyMessageText(m.content)}
                                className={messageActionClass}
                              >
                                <Copy size={15} strokeWidth={1.5} />
                              </button>
                              <button
                                type="button"
                                title="引用回复"
                                aria-label="引用回复"
                                onClick={() => setInput((v) => `> ${m.content}\n${v}`)}
                                className={messageActionClass}
                              >
                                <CornerUpLeft size={15} strokeWidth={1.5} />
                              </button>
                            </MessageActions>
                          </div>
                        </div>
                      </div>
                    );
                  })}
                {/* 2026-10-27 loop 批 9: 「这次运行」步骤卡移出消息列 → composer 上方右端
                    (data-xlb-run-card, OMB VerifyCard 位皮); 不再占消息流位置 */}
                {/* 2026-10-26 批 5: busy 呼吸脸（live 出字后让位给真流, 避免与 ⏳ 状态行重复） */}
                {busy && active && !live && <XlbBusyPresence />}
                {live && (
                  <div
                    className="animate-msg-in rounded-2xl"
                    style={{
                      alignSelf: "flex-start",
                      maxWidth: "var(--chat-bubble-max)",
                      background: "var(--color-card)",
                      color: "var(--color-ink)",
                      padding: "10px 16px",
                      fontSize: 15,
                      lineHeight: 1.6,
                      opacity: 0.85,
                    }}
                  >
                    <ChatMarkdown text={live} />
                  </div>
                )}
              </div>
            </GlassScroller>
          </div>

          {/* ── 审批卡（M1）：后端挂起的工具调用，allow/deny 走 /approve ── */}
          {pendingApprovals.length > 0 && (
            <div style={{ padding: "8px 8% 0" }}>
              {pendingApprovals.map((a) => (
                <ApprovalCard key={a.id} req={a} onDecide={decide} />
              ))}
            </div>
          )}

          {/* ── 已决审批（2026-10-26 批 2）：settled 单行降级留在场, done/error 清 ── */}
          {resolvedApprovals.length > 0 && (
            <div style={{ padding: "8px 8% 0" }}>
              {resolvedApprovals.map((r) => (
                <ApprovalCard key={`resolved-${r.req.id}`} req={r.req} onDecide={decide} resolved={r.decision} />
              ))}
            </div>
          )}

          {/* ── 2026-10-27 loop 批 9: 「这次运行」步骤卡浮于 composer 上方右端 ──
              皮源 = OMB VerifyCard（w-[22rem] 右端; ChatView composerDock 同款位置）;
              壳无「保存为技能」后端 → 卡内 X/chevron 双钮保留, 不加 skill 钮（记案） ── */}
          {steps.length > 0 && (
            <div
              data-xlb-run-card
              style={{ display: "flex", justifyContent: "flex-end", padding: "0 8% 4px" }}
            >
              <ToolSteps steps={steps} source={stepsSource} />
            </div>
          )}

          {/* ── 输入区（2026-10-26 mascot: 左 = chips + 输入框, 右 = Maus 三态小雷） ── */}
          <div
            style={{
              padding: "10px 8% 16px",
              borderTop: "1px solid var(--color-hairline)",
              display: "flex",
              gap: 14,
              alignItems: "flex-end",
            }}
          >
            <div style={{ flex: 1, minWidth: 0 }}>
            {slashCands.length > 0 && (
              <div
                style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}
                data-testid="slash-pick"
              >
                {slashCands.map((c, i) => (
                  <button
                    key={c.name}
                    onMouseDown={(e) => e.preventDefault()} // 保持 textarea 焦点（Enter/方向键接力）
                    onClick={() => setInput(`/${c.name} `)}
                    style={{
                      border: i === cmdHi ? "1px solid var(--color-accent)" : "1px solid var(--color-hairline)",
                      background: i === cmdHi ? "color-mix(in srgb, var(--color-accent) 14%, transparent)" : "transparent",
                      borderRadius: 8, padding: "4px 10px", cursor: "pointer", fontSize: 12, color: "var(--color-ink)",
                    }}
                  >
                    <b>/{c.name}</b> <span style={{ opacity: 0.65 }}>{c.desc}</span>
                    {c.engine && <span style={{ color: "var(--color-accent)" }}>⚡</span>}
                  </button>
                ))}
              </div>
            )}
            {mentionCands.length > 0 && (
              <div
                style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}
                data-testid="mention-pick"
              >
                {mentionCands.map((b, i) => (
                  <button
                    key={b.id}
                    onMouseDown={(e) => e.preventDefault()} // 保持 textarea 焦点（Enter/方向键接力）
                    onClick={() => applyMention(b.name)}
                    title={`@${b.name} 派活给 bot 本人（结果定向私回本会话${b.permission === "ask" ? " · 严格规矩: 危险操作需放行集" : ""}）`}
                    style={{
                      border: i === botHi ? "1px solid var(--color-accent)" : "1px solid var(--color-hairline)",
                      background: i === botHi ? "color-mix(in srgb, var(--color-accent) 14%, transparent)" : "transparent",
                      borderRadius: 8, padding: "4px 10px", cursor: "pointer", fontSize: 12, color: "var(--color-ink)",
                    }}
                  >
                    <b>@{b.name}</b>
                    {b.permission === "ask" && <span style={{ color: "var(--color-accent)" }}> 严格</span>}
                    {b.permission !== "ask" && b.model ? <span style={{ opacity: 0.65 }}>{b.model}</span> : null}
                  </button>
                ))}
              </div>
            )}
            {/* 2026-10-27 loop 批 7: composer 卡 OMB 皮（5199 OMB composer card:
                rounded-3xl bg-composer px-2 py-1.5 ring-1 ring-composer-ring; 旧 10px 圆角 border 卡撤） */}
            {/* 2026-12-06 P0: 附件（POST /api/upload，路径拼进消息） */}
            {attachments.length > 0 ? (
              <div className="mb-1.5 flex flex-wrap gap-1.5">
                {attachments.map((a, i) => (
                  <span key={a.path + i} className="inline-flex items-center gap-1 rounded-full border border-hairline/60 bg-raised/50 px-2 py-0.5 text-[11px] text-ink-secondary">
                    <Paperclip size={10} aria-hidden /> {a.name}
                    <button type="button" aria-label={`移除 ${a.name}`} onClick={() => setAttachments((cur) => cur.filter((_, j) => j !== i))} className="ml-0.5 text-ink-tertiary hover:text-danger"><X size={10} /></button>
                  </span>
                ))}
              </div>
            ) : null}
            <div
              className="flex items-end gap-1 rounded-3xl bg-composer px-2 py-1.5 ring-1 ring-composer-ring"
            >
              <input
                ref={fileInputRef}
                type="file"
                multiple
                className="hidden"
                onChange={(e) => { void uploadFiles(e.target.files); e.target.value = ""; }}
              />
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                title="附加文件（图片/PDF/文档，最大 10MB）"
                aria-label="附加文件"
                className="flex size-8 shrink-0 items-center justify-center rounded-full text-ink-secondary transition-colors hover:bg-raised/50 hover:text-ink"
              >
                <Paperclip size={15} aria-hidden="true" />
              </button>
              <textarea
                ref={composerRef}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (slashCands.length > 0) {
                    if (e.key === "ArrowDown") { e.preventDefault(); setCmdHi((h) => (h + 1) % slashCands.length); return; }
                    if (e.key === "ArrowUp") { e.preventDefault(); setCmdHi((h) => (h - 1 + slashCands.length) % slashCands.length); return; }
                    if (e.key === "Tab") { e.preventDefault(); setInput(`/${slashCands[0].name} `); return; }
                    if (e.key === "Escape") { e.preventDefault(); setInput(""); return; }
                    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); setInput(`/${slashCands[cmdHi].name} `); return; }
                  }
                  if (mentionCands.length > 0) {
                    if (e.key === "ArrowDown") { e.preventDefault(); setBotHi((h) => (h + 1) % mentionCands.length); return; }
                    if (e.key === "ArrowUp") { e.preventDefault(); setBotHi((h) => (h - 1 + mentionCands.length) % mentionCands.length); return; }
                    if (e.key === "Tab") { e.preventDefault(); applyMention(mentionCands[0].name); return; }
                    if (e.key === "Escape") { e.preventDefault(); if (openMention) setInput(input.slice(0, input.length - openMention[0].length)); return; }
                    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); applyMention(mentionCands[Math.min(botHi, mentionCands.length - 1)].name); return; }
                  }
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    void send();
                  }
                }}
                rows={1}
                placeholder={active ? "给小雷发指令…（Enter 发送，Shift+Enter 换行）" : "先选一个会话"}
                disabled={!active}
                className="max-h-[9rem] min-h-6 w-full flex-1 resize-none overflow-y-auto bg-transparent px-1 py-1 text-[15px] leading-6 placeholder:text-ink-secondary focus:outline-none"
              />
              {busy ? (
                /* 2026-10-27 loop 批 1: composer 钮 OMB 圆图标钮皮（size-8 rounded-full; 旧长方块钮撤除） */
                <button
                  onClick={() => void stop()}
                  data-xlb-composer-stop
                  title="停止运行"
                  aria-label="停止运行"
                  className="flex size-8 shrink-0 items-center justify-center rounded-full border border-danger/40 text-danger transition-colors hover:bg-danger/10"
                >
                  <Square size={12} fill="currentColor" aria-hidden="true" />
                </button>
              ) : (
                <button
                  onClick={() => void send()}
                  disabled={!active || !input.trim()}
                  data-xlb-composer-send
                  title="发送（Enter）"
                  aria-label="发送"
                  className="flex size-8 shrink-0 items-center justify-center rounded-full bg-accent text-accent-ink transition-opacity hover:opacity-90 disabled:opacity-40"
                >
                  <Send size={14} aria-hidden="true" />
                </button>
              )}
              {!busy && active && active.messages.some((m) => m.role === "user") && (
                <button
                  onClick={() => void regenerate()}
                  disabled={!active}
                  data-xlb-composer-retry
                  title="重新生成最后一条回复（截断到最后一条用户消息再跑）"
                  aria-label="重新生成最后一条回复"
                  className="flex size-8 shrink-0 items-center justify-center rounded-full border border-hairline/60 text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
                >
                  <RotateCw size={14} aria-hidden="true" />
                </button>
              )}
            </div>
            </div>
            {/* 小雷头像（2026-12-11 形象统一）: 静态 SVG 硬框 / 三态动画 Maus 撤 → 数字人图片
                （XlbBotAvatar + XLB_BUILTIN_BOT, 与 user bot 同图渲染），右下角对齐输入区
                （外层 flex alignItems:flex-end 已钉底, 头像自带 flexShrink:0） */}
            <XlbBotAvatar profile={XLB_BUILTIN_BOT} size={52} className="rounded-full" />
          </div>
        </main>
        ) : view === "group" ? (
          /* 群视图（2026-12-11）：全高全宽容器 —— 撤 1100px 居中限宽 + 无高度内层（旧「maxWidth 1100 +
             margin auto + 内层无 height」让群卡片 flex:1 塌成左上角一小块, 用户现场截图）。
             群消息流自己 overflowY auto, 外层不滚。 */
          <main style={{ flex: 1, minWidth: 0, minHeight: 0, background: "var(--color-app)", display: "flex", flexDirection: "column", padding: "18px 22px" }}>
            <div className="xlb-view-in" style={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
              <GroupView groups={groups} loading={viewLoading} note={viewNote} api={api} onGroupsChanged={setGroups} bots={allBots} sessionBotMap={sessionBotMap} selectedGid={groupSel} onSelectGid={setGroupSel} createNonce={groupCreateNonce} />
            </div>
          </main>
        ) : (
          /* ── M3 扩展广场视图（非 chat）：单一滚动区 + 顶栏同色 ── */
          <main style={{ flex: 1, overflowY: "auto", padding: "18px 22px", background: "var(--color-app)", minWidth: 0 }}>
            {/* 任务#5：视图切换轻过渡（key 变 → 重放 xlb-view-in；reduced-motion 时自动关） */}
            <div key={view} className="xlb-view-in" style={{ maxWidth: 1100, margin: "0 auto", display: "flex", flexDirection: "column" }}>
              {view === "plaza" && <PlazaView plugins={plugins} loading={viewLoading} note={viewNote} />}
              {view === "tools" && (
                <ToolsView tools={toolRows} loading={viewLoading} note={toolMeta.note} builtinCount={toolMeta.builtin} mcpCount={toolMeta.mcp} />
              )}
              {view === "providers" && <ProvidersView providers={providerRows} loading={viewLoading} note={viewNote} onPick={(p) => void dispatchProvider(p)} />}
              {view === "mcp" && <McpView servers={mcpRows} loading={viewLoading} note={viewNote} api={api} onChanged={() => void loadView("mcp")} />}
              {view === "devices" && <DevicesView api={api} />}
              {view === "xiaolei" && <XiaoleiView api={api} />}
              {view === "pulse" && <PulseView dashboard={dash} health={health} loading={viewLoading} note={viewNote} />}
              {view === "dag" && <DagView data={orch} loading={viewLoading} note={viewNote} api={api} />}
              {view === "wf" && <WfView data={wfRuns} loading={viewLoading} note={viewNote} />}
              {view === "goal" && <GoalLoopView loops={loops} loading={viewLoading} note={viewNote} api={api} driver={goalDriver} onLoopsChanged={() => void loadView("goal")} />}
              {view === "automation" && <AutomationsView schedules={schedules} webhooks={webhooks} checkpoints={checkpoints} driver={scheduleDriver} loading={viewLoading} note={viewNote} api={api} onChanged={() => void loadView("automation")} />}
              {view === "live" && <LiveView api={api} />}
            </div>
          </main>
        )}
        {/* 2026-10-28 loop 批 14: 小雷 bot 信息侧滑面板（顶栏 data-xlb-bot-pill 开; OMB bot-panel 皮源;
            只上壳有后端项; 跳转 Apps 面板 / 工具视图时先关本面板, 防双面板叠压）
            2026-10-29 loop 批 16: 面板跟「active 会话归属的 bot」走（activeOwnerBot）;
            Settings tab = bot 档案编辑/删除面（user bot 可改可删, 内置小雷档案面只读; 壳侧 localStorage）
            2026-12-10 用户拍板「不想让它做覆盖，分成三块区域」: 从顶层 absolute 覆盖层 → 本 flex 行静态第三列
            （sidebar | main | bot panel; OMB ActivityPanel/NotificationsPanel 同款 idiom, max-md 回落覆盖层）;
            关闭时组件内 return null（open=false）, 布局回两列 */}
        <XlbBotPanel
          api={api}
          active={active}
          busy={busy}
          providers={providerRows}
          bot={activeOwnerBot}
          ownedCount={ownedSessionCount}
          open={botPanelOpen}
          onClose={() => setBotPanelOpen(false)}
          onPatch={(req) => void patchActive(req)}
          onUpdateBot={(patch) => updateBot(activeOwnerBot.id, patch)}
          onArchiveBot={() => archiveBot(activeOwnerBot.id)}
          onMemorySave={(content) => saveBotMemory(activeOwnerBot.id, content)}
          onOpenApps={(s) => {
            setBotPanelOpen(false);
            setApps(s);
          }}
          onOpenToolsView={() => {
            setBotPanelOpen(false);
            setView("tools");
          }}
          onOpenView={(v) => {
            setBotPanelOpen(false);
            setView(v);
          }}
        />
      </div>
      {/* 2026-10-26 批 5: 8 视图首用引导（portal 到 body, 断点存 localStorage, 完成即永不再现） */}
      <XlbOnboarding />
      {/* M0 局部样式：markdown 排版 + 流式光标 */}
      <style>{`
        .xlb-app { font-family: var(--font-sans, ui-sans-serif, system-ui, sans-serif); }
        .xlb-md :is(p,ul,ol,pre,table){ margin: .5em 0 } .xlb-md > :first-child{ margin-top: 0 }
        .xlb-md pre{ background: var(--color-inset); border: 1px solid var(--color-hairline); border-radius: 8px; padding: 10px; overflow-x: auto; font-size: 13px }
        .xlb-md code{ font-family: ui-monospace, monospace; font-size: .92em }
        .xlb-md table{ border-collapse: collapse; width: 100% } .xlb-md th,.xlb-md td{ border: 1px solid var(--color-hairline); padding: 4px 8px }
        .xlb-cursor{ display: inline-block; width: 7px; height: 1em; background: var(--color-accent); margin-left: 2px; vertical-align: text-bottom; animation: caret-blink 1s step-end infinite }
        /* ── 任务#5 微交互（OMB 语言：轻过渡 + hover 反馈, 全限 .xlb-app 作用域） ──
           2026-10-27 loop 批 1: .xlb-row 撤除（会话行迁 OMB 卡片皮 hover:bg-raised/40） */
        .xlb-app .xlb-view-in{ animation: xlb-view-in .18s cubic-bezier(.22,1,.36,1) }
        @keyframes xlb-view-in { from { opacity: 0; transform: translateY(4px) } }
        .xlb-app .xlb-card-hover{ transition: border-color .15s ease, box-shadow .15s ease }
        .xlb-app .xlb-card-hover:hover{ border-color: color-mix(in srgb, var(--color-ink-secondary) 45%, var(--color-hairline)); box-shadow: 0 1px 8px rgba(0,0,0,.07) }
        /* 2026-10-26 批 2: 模型输入 PILL 皮 focus 描边（accent, 静态样式不进 motion 守卫） */
        .xlb-app .xlb-pill-input{ transition: border-color .15s ease }
        .xlb-app .xlb-pill-input:focus{ border-color: var(--color-accent) }
        @media (prefers-reduced-motion: reduce){
          .xlb-app .xlb-view-in{ animation: none }
          .xlb-app .xlb-card-hover, .xlb-app .xlb-pill-input{ transition: none }
          .xlb-cursor{ animation: none }
        }
        /* 2026-10-26 批 D: 聊天列运动双守卫（msg-in 入场 + MessageActions 淡入/hover 过渡）——
           media + :root[data-reduced-motion] 属性镜像（ViewKit L107-108 模式; 关闭时留静态灰底不闪） */
        @media (prefers-reduced-motion: reduce){
          .xlb-app [data-message-row]{ animation: none }
          .xlb-app [data-message-row] *{ transition: none }
        }
        :root[data-reduced-motion="true"] .xlb-app [data-message-row],
        :root[data-reduced-motion="true"] .xlb-app [data-message-row] *{ animation: none !important; transition: none !important }
      `}</style>
    </div>
  );
}
