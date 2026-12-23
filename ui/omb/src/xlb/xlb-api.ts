/**
 * XlbApi — 小雷版 agent 后端的薄客户端（M0）。
 *
 * 后端 = `api/routes/session_adapter.py`（8001 核心，8000 代理 /api → 8001）。
 * 协议类型来自 ui/xiaolei-protocol/protocol.ts。
 *
 * 基址解析顺序：window.__XLB_API_BASE__ > localStorage("xlb.apiBase") > 同源。
 * dev 下 vite 把 /api 代理到 127.0.0.1:8000（见 vite.config.ts）。
 */
import type {
  XlbApproveReq,
  XlbChatReq,
  XlbSession,
  XlbSessionCreateReq,
  XlbSessionPatchReq,
  XlbSseEvent,
} from "../../../xiaolei-protocol/protocol";

import { useCallback, useEffect, useRef, useState } from "react";

// 会话类型随 xlb-api 面再导出（GroupView 建群成员选择器要按会话列 bot）
export type { XlbSession } from "../../../xiaolei-protocol/protocol";

declare global {
  interface Window {
    __XLB_API_BASE__?: string;
  }
}

export function xlbApiBase(): string {
  const fromWindow = window.__XLB_API_BASE__ ?? "";
  if (fromWindow) return fromWindow.replace(/\/+$/, "");
  try {
    const stored = window.localStorage.getItem("xlb.apiBase") ?? "";
    if (stored) return stored.replace(/\/+$/, "");
  } catch {
    /* storage blocked — fall through */
  }
  return ""; // same origin
}

async function json<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${xlbApiBase()}${path}`, {
    ...init,
    headers: { "content-type": "application/json", ...(init?.headers ?? {}) },
  });
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      detail = `${res.status} ${(await res.json()).detail ?? ""}`.trim();
    } catch {
      /* body not json */
    }
    throw new Error(`XLB API ${path}: ${detail}`);
  }
  return (await res.json()) as T;
}

/** 未知 type 原样透传（forward-compatible） */
export type XlbEventSink = (ev: XlbSseEvent | ({ type: string } & Record<string, unknown>)) => void;

/** M1.7 provider 健康行（协议 XlbSseEventFuture['provider.health'] 形状；本 build 按 model 分桶） */
export interface XlbProviderHealthRow {
  provider: string;
  success_3min: number;
  rpm_eff: number;
  inflight: number;
  queue_depth: number;
}

export interface XlbProviderHealth {
  providers: XlbProviderHealthRow[];
  /** 本进程在飞 agent 回合数（无 per-provider 闸的 build 语义近似） */
  inflight: number;
  ts: number;
}

/** M1.7 在飞后台子代理行（协议 XlbSseEventFuture['agent'] 形状 + 附加字段） */
export interface XlbAgentRow {
  task_id: string;
  phase: string;
  mailbox_digest: string;
  mailbox_depth?: number;
  task?: string;
  profile?: string;
}

export interface XlbSessionAgents {
  sid: string;
  agents: XlbAgentRow[];
  live: number;
}

/* ── M3 扩展广场：薄路由数据形状（后端 api/extensions.py；不可用时页面降级空表） ── */

/** 插件市场行（三通道：bundled / user / entry-point；facets = 该插件注册的 6 可插拔面） */
export interface XlbPluginRow {
  name: string;
  description?: string;
  channel: "bundled" | "user" | "entry-point" | "unknown";
  facets: string[];
  sandbox?: boolean;
  enabled?: boolean;
  version?: string;
}

export interface XlbPlugins {
  plugins: XlbPluginRow[];
  /** 扫描失败等降级信息（优雅降级，不是 HTTP 错） */
  note?: string;
  total: number;
}

/** 工具行（内置 + MCP；source 标来源，shadowed = 被内置同义工具抑制） */
export interface XlbToolRow {
  name: string;
  description?: string;
  source: "builtin" | "mcp" | "plugin" | "unknown";
  server?: string;
  shadowed?: boolean;
  /** 参数 schema 摘要（JSON Schema 顶层 property 名），展开才取全文 */
  param_keys?: string[];
}

export interface XlbTools {
  tools: XlbToolRow[];
  builtin_count: number;
  mcp_count: number;
  note?: string;
  total: number;
}

/** agency 专家路径（System B）已随主线删除 → 换成模型 provider 矩阵（真实数据源 = provider_registry） */
export interface XlbProviderRow {
  name: string;
  display_name: string;
  /** 凭据在位（env_vars 至少一个非空）→ 可用 */
  available: boolean;
  default_model: string;
  /** 模型名含该关键字 → 路由到本档案 */
  model_keyword: string;
  auth_type: string;
  supports_vision: boolean;
  force_non_stream: boolean;
  model_passthrough: boolean;
}

export interface XlbProviders {
  providers: XlbProviderRow[];
  note?: string;
  total: number;
}

/** 配置的 MCP server（不实际连接；connected 若可得则带） */
export interface XlbMcpServerRow {
  name: string;
  transport: "stdio" | "http" | "unknown";
  command?: string;
  url?: string;
  description?: string;
  source?: string;
  enabled?: boolean;
  tool_count?: number;
  connected?: boolean | null;
}

export interface XlbMcp {
  servers: XlbMcpServerRow[];
  note?: string;
  total: number;
}

/** Pulse 仪表盘：会话账本统计 + LLM 延迟曲线（JSONL 聚合，近 24h 分 10min 桶） */
export interface XlbDashboard {
  sessions_today: number;
  sessions_total: number;
  tool_calls_24h: number;
  llm_calls_24h: { ok: number; fail: number };
  /** [{ ts: 桶起点 epoch_s, ok, fail, median_ms }] 24h / 10min 桶 */
  latency_bars: Array<{ ts: number; ok: number; fail: number; median_ms: number }>;
  note?: string;
  ts: number;
}

/** 账本重建的 orchestrate 单任务（deps 未落账 → edges 恒 []，前端只按 state 着色） */
export interface XlbOrchTask {
  id: string;
  state: string;
  summary: string;
}
export interface XlbOrchRun {
  ts: string;
  session_id: string;
  task: string;
  success: boolean;
  tasks: XlbOrchTask[];
  /** 依赖边（to 依赖 from）；2026-10-24 账本 tool_args 落 depends_on 后真重建，旧账本 = [] */
  edges: Array<{ from: string; to: string }>;
  /** edges 是否可信（[] 且 false = 账本未落 deps，前端按无边单列铺 + 注脚） */
  deps_known?: boolean;
  /** 2026-10-25: tool_args tasks= 段声明的 task id（保序去重）；旧端点/无 tool_args = []
   *  前端据此把「声明了但账本无执行行」的 task（如被编排门拦截未排上）补位成幽灵节点 */
  declared?: string[];
}
/** M3 DAG 面板：最近 N 次 orchestrate 的真实账本重建（无记录 → has_data=false + note） */
export interface XlbOrchestrate {
  has_data: boolean;
  runs: XlbOrchRun[];
  note?: string;
  ts: number;
}

/** 单次 run 的账本行全文（「查看全文」端点；ts/session_id 为 XlbOrchRun 原样两字段） */
export interface XlbOrchRunFull {
  found: boolean;
  ts: string;
  session_id: string;
  /** 账本行 content 原样（保留 \n；超 50000 字截断 + truncated_full=true） */
  content: string;
  truncated_full?: boolean;
  task?: string;
  success?: boolean;
  tool_args?: string;
  note?: string;
}

/** JS 编排快照单节点（persist_workflow_run 的 agent_graph.nodes; Node 桥收集, 旧快照字段可能缺失） */
export interface XlbWfNode {
  label: string;
  prompt?: string;
  status?: string;
  duration?: number;
  phase?: string;
  model?: string;
}
/** 单次 JS 编排运行快照（GET /api/extensions/workflow-runs; cc-haha 只读画布数据源） */
export interface XlbWorkflowRun {
  ts: number;
  ts_iso: string;
  label: string;
  success: boolean;
  error?: string;
  elapsed?: number;
  agent_count?: number;
  /** agent 写的 JS 编排源码（只读展示） */
  script?: string;
  /** 真实执行图：nodes = agent() 调用轨迹, edges = $dag 依赖边（from → to, to 依赖 from） */
  agent_graph?: { nodes: XlbWfNode[]; edges: Array<{ from: string; to: string }> };
  phases?: Array<{ title: string; detail?: string; agent_calls?: number; elapsed?: number }>;
  model_records?: Record<string, number>;
  budget?: Record<string, number>;
  session_id?: string;
  path?: string;
  /** B1 2026-10-30: 归属 bot 工作区（快照按 bot 分桶；旧快照无此键 → 后端回填 "小雷"） */
  bot?: string;
}
/** 最近 N 次 JS 编排快照（无快照 → has_data=false + note） */
export interface XlbWorkflowRuns {
  has_data: boolean;
  runs: XlbWorkflowRun[];
  note?: string;
}


/* ── BOT 大圈（群）P0 T2: 群数据类型 ── */
export interface XlbGroupMember {
  id: string;
  name: string;
}
export interface XlbGroup {
  gid: string;
  name: string;
  member_sids: string[];
  lead_sid?: string | null;
  members?: XlbGroupMember[];
  member_names?: Record<string, string>; // sid → 显示名（随群定义落库, 说话人标签/@ 补全候选名）
  created?: number;
}
export interface XlbGroupMessage {
  ts: number;
  role: string; // "user" | "bot"
  from_sid?: string | null;
  text: string;
  routed_to?: string[] | null;
  mode?: string | null;
  seq: number;
}
export interface XlbGroupDetail {
  gid: string;
  name: string;
  member_sids: string[];
  lead_sid?: string | null;
  members?: XlbGroupMember[];
  member_names?: Record<string, string>;
  messages: XlbGroupMessage[];
  created?: number;
}
/** 建群请求体（POST /api/groups）：成员 = 你自己的 session sid；
 *  member_names 随群定义落库（说话人标签 / @ 补全候选名的数据源，缺省前端 sid 兜底）。 */
export interface XlbGroupCreateReq {
  name: string;
  member_sids: string[];
  lead_sid?: string | null;
  member_names?: Record<string, string>;
}

/** 单会话工具步骤（任务#2: 信任模式零事件流 → done 后账本回放兜底）。
 *  来源 GET /api/sessions/{sid}/tool-steps（账本 role=tool 行, extensions.list_tool_steps）。
 *  ok: true 成功 / false 失败 / undefined 未知（旧账本行 tool_success 缺失）。 */
export interface XlbToolStep {
  tool: string;
  ok?: boolean | null;
  args_digest?: string;
  output_digest?: string;
  ts?: string;
  /** 2026-10-26 耗时增强（additive, 仅新数据有; 旧行/账本回放缺键时前端显 "—"）:
   *  步开始时刻 epoch 秒（float）, 完成步耗时毫秒（int, 审批等待计入）,
   *  账本回放行的 ts ISO 字符串解析出的 epoch 秒（可选定位）。 */
  started_ts?: number;
  duration_ms?: number;
  ts_epoch?: number;
}

/** CLI 全量命令目录分组（GET /api/extensions/ui-commands-catalog; 单源 = cli.command_panel 分组 + COMMAND_HELP） */
export interface XlbCommandCatalog {
  groups: {
    title: string;
    commands: { name: string; desc: string; executable: boolean; example?: string; engine?: boolean }[];
  }[];
  /** cli 目录不可用时的提示（非空即 groups 为空） */
  note?: string;
}

/** UI 快捷命令行（GET /api/extensions/ui-commands; 单源 = 后端 UI_COMMANDS, 含 example/engine） */
export interface XlbUiCommandRow {
  name: string;
  desc: string;
  /** 参数用法示例（LLM 任务 = 示例任务文本; 静态命令 = 参数写法; 无参数 = 空串） */
  example?: string;
  /** 2026-10-26 批 C: 经引擎转发的小雷 LLM 任务命令（面板里 ⚡ 标, Enter 填输入框而非直接发射） */
  engine?: boolean;
}

/** bot 面板「详情」三项真数据摘要（GET /api/extensions/bot-context；2026-11-24 替换「暂未开放」） */
export interface XlbBotContext {
  system_prompt: { available: boolean; chars: number; lines: number; path?: string; note?: string };
  skills: { total: number; names: string[]; note?: string };
  memory: { facts: number; preferences: number; recent: string[]; note?: string };
}

/** 2026-12-10 第 4 部分：bot 档案家行（GET/POST /api/bots · PATCH /api/bots/{id}；
 *  后端 state_dir()/bots/<id>.json + <id>.memory.md；执行层按档案装配注入） */
export interface XlbBot {
  id: string;
  name: string;
  builtin: boolean;
  archived: boolean;
  hue?: string;
  avatar?: string;
  /** 档案人设（= 旧壳侧 systemPrompt；执行层注入上限 2000 字） */
  soul?: string;
  /** 模型缺省继承源（会话 model 为空时用档案 model） */
  model?: string;
  /** 权限倾向（ask/auto/full/edits；映射执行层为 P1, 此处先同步档案字段） */
  permission?: string;
  alwaysAllow?: string[];
  /** null = 全部 MCP（执行层不过滤）; [] 表示显式清空 */
  mcpServers?: string[] | null;
  /** 云电脑面（2026-12-10 用户拍板「这个 bot 云连接的是哪部分云电脑」）：
 *  local=本机 / cloud=云电脑(看 cloudBackend+machine) / vm / browser / off */
  computer?: "local" | "cloud" | "vm" | "browser" | "off" | string;
  /** cloud 时的后端：box / vps */
  cloudBackend?: string;
  /** 机器标签（本机=主机名；云=机器名/ID） */
  machine?: string;
  createdAt?: number;
  updatedAt?: number;
  /** MEMORY.md 字数（长期记忆文件, 与 soul 成对注入执行层） */
  memoryChars?: number;
}
export interface XlbBots {
  bots: XlbBot[];
  total: number;
}
export interface XlbBotCreateReq {
  name: string;
  hue?: string;
  avatar?: string;
  soul?: string;
  model?: string;
  permission?: string;
  alwaysAllow?: string[];
  mcpServers?: string[] | null;
  computer?: string;
  cloudBackend?: string;
  machine?: string;
  memory?: string;
}
export interface XlbBotPatchReq {
  name?: string;
  hue?: string;
  avatar?: string;
  soul?: string;
  model?: string;
  permission?: string;
  alwaysAllow?: string[];
  mcpServers?: string[] | null;
  computer?: string;
  cloudBackend?: string;
  machine?: string;
}

/* ── 外层循环（/goal 一次性 · /loop 事件触发）网页能力，对应后端 /api/goal-loop/* ── */
export interface XlbLoopTask {
  desc: string;
  done: boolean;
}
export interface XlbLoopCondition {
  desc: string;
  satisfied: boolean;
}
/** 循环列表行 + 详情共形（GET /loops · /loops/{id}） */
export interface XlbLoop {
  loop_id: string;
  session_id: string;
  iteration: number;
  exit_reason: string | null;
  done: boolean;
  watch: boolean;
  saved_at?: string;
  tasks: XlbLoopTask[];
  conditions: XlbLoopCondition[];
  max_iterations: number;
  /** 仅详情/列表补字段：是否仍有 pending（= !done） */
  pending?: boolean;
}
/** 驱动状态灯（GET /driver · /loops 顶层 · /loops/{id} 内嵌） */
export interface XlbGoalLoopDriver {
  enabled: boolean;
  running: boolean;
  on: boolean;
  env: string;
  interval_s: number;
}
/** POST /loops 建循环请求体 */
export interface XlbLoopStartReq {
  task: string;
  condition?: string;
  /** true = /loop 事件触发型（进 watch 驱动）；false = /goal 一次性自检 */
  watch?: boolean;
  max_iterations?: number;
  session_id?: string;
  /** 发起后是否立即跑一轮（默认 true） */
  run_now?: boolean;
}
/** POST /loops/{id}/add 追加请求体 */
export interface XlbLoopAddReq {
  task?: string;
  condition?: string;
}

/* ── 自动化（定时计划 + Webhook）网页能力，对标 OMB Automations 面板 ──
 * 后端：/api/schedule/*（api/routes/schedule.py）与 /api/webhook/*（网关别名，
 * 原生 /webhook/* 保留兼容）。2026-11-26 接入。 */
export interface XlbSchedule {
  id: string;
  trigger: "date" | "interval" | "cron";
  expr: string;
  task: string;
  user_id: string;
  session_id: string;
  enabled: boolean;
  max_runs: number | null;
  run_count: number;
  created_at: string;
  next_run: string | null;
  done: boolean;
}
export interface XlbScheduleDriver {
  env: string;
  started: boolean;
}
export interface XlbScheduleAddReq {
  trigger: string;
  expr: string;
  task: string;
  user_id?: string;
  session_id?: string;
  max_runs?: number | null;
  enabled?: boolean;
}
export interface XlbWebhook {
  id: string;
  secret: string;
  task: string;
  user_id: string;
  session_id: string;
  enabled: boolean;
  max_trigger: number | null;
  trigger_count: number;
  created_at: string;
  last_triggered: string | null;
  last_result: string | null;
  done: boolean;
}
export interface XlbWebhookAddReq {
  task: string;
  secret?: string;
  user_id?: string;
  session_id?: string;
  max_trigger?: number | null;
  enabled?: boolean;
}
/** 影子 git 快照元信息（/api/checkpoints） */
export interface XlbCheckpoint {
  id: string;
  label: string;
  workdir: string;
  ts: string;
}
export interface XlbCheckpointDiff {
  ok: boolean;
  lines: string[];
  note?: string;
}

/* ── 实时画面（Browser Live / Screen Watch）2026-11-26 ── */
export interface XlbLiveLock {
  locked: boolean;
  reason: string;
  since: number | null;
}
export interface XlbLiveBrowserStatus {
  channel: string;
  has_frame: boolean;
  frame_count: number;
  last_ts: number | null;
  subscribers: number;
}
export interface XlbLiveStatus {
  browser: XlbLiveBrowserStatus;
  lock: XlbLiveLock;
  stream?: Record<string, unknown>;
  takeover?: XlbTakeoverStatus;
  target_window?: XlbTargetWindow;
  agent_display?: XlbAgentDisplayStatus;
}
export interface XlbAgentDisplayStatus {
  running: boolean;
  display_id: number | null;
  fps: number;
  frames: number;
  last_ts: number;
  last_error: string;
  channel: string;
  displays: Array<{ id: number; width: number; height: number; origin_x: number; origin_y: number; main: boolean }>;
}
export interface XlbTargetWindow {
  window_id: string;
  app: string;
  title: string;
  source: string;
  set_at: number | null;
}
export interface XlbTakeoverStatus {
  held: boolean;
  owner: string;
  reason: string;
  session: string;
  port: number | null;
}
export interface XlbLiveFrame {
  type: "frame";
  data: string;             // base64 PNG（不带 data: 前缀）
  mime: string;
  meta: Record<string, unknown>;
  ts: number;
}

/** 2026-12-06 P0：跨设备/多服务器 */
export interface XlbDeviceStatus {
  lan_addresses: string[];
  lan_url: string;
  service_name: string;
  service_type: string;
  advertise_available: boolean;
}
export interface XlbServerRow {
  id: string; name: string; url: string; device_id: string;
  scope: string; token_redacted: string; added_at: number;
}
export interface XlbDeviceRow {
  device_id: string; scope: string; token_hash: string;
  issued_at: number; redacted_token: string;
}

export interface XlbSessionApi {
  /** ~/.xiaolei 统一数据总线 */
  xlbOverview(): Promise<{ root: string; dirs: Record<string, { count: number; mtime: number }>; files: Record<string, { exists: boolean; mtime: number }>; ts: number }>;
  xlbModelSelection(): Promise<{ model: string; provider: string; display: string }>;
  setXlbModelSelection(model: string, provider?: string): Promise<{ model: string; provider: string; display: string }>;
  xlbProfiles(): Promise<{ profiles: Array<{ user_id: string; name: string | null; facts: number; preferences: number; updated_at?: string; file: string }>; total: number }>;
  xlbDomain(name: string, limit?: number): Promise<{ name: string; items: Array<{ name: string; is_dir: boolean; size: number; mtime: number }>; total: number }>;
  xlbFile(name: string, filename: string): Promise<{ name: string; content: string; truncated: boolean }>;
  xlbEnvKeys(): Promise<{ keys: string[]; total: number; note: string }>;
  xlbAddFact(userId: string, content: string, category?: string): Promise<{ ok: boolean; facts: number }>;
  /** 跨设备/多服务器 */
  deviceStatus(): Promise<XlbDeviceStatus>;
  listServers(): Promise<XlbServerRow[]>;
  addServer(req: { name: string; url: string; code: string; device_id: string; scope?: string }): Promise<XlbServerRow & { token: string }>;
  removeServer(id: string): Promise<{ ok: boolean }>;
  issuePairingCode(deviceId: string, scope?: string): Promise<{ code: string; device_id: string; ttl_s: number }>;
  listDevices(): Promise<{ devices: XlbDeviceRow[]; total: number }>;
  exportBotPackage(outputPath?: string): Promise<{ path: string; size: number }>;
  importBotPackage(path: string): Promise<{ imported: number; skipped: number; errors: string[] }>;
  /** 附件上传（POST /api/upload，返回服务端路径，消息里引用让 agent 读） */
  uploadAttachment(file: File): Promise<{ success: boolean; file_path: string; filename: string; file_size: number; message: string }>;
  /** MCP 服务器管理（网页端添加/删除/启停/连接） */
  listMcpServers(): Promise<{ servers: XlbMcpServerRow[]; total: number }>;
  addMcpServer(req: { name: string; transport: string; command?: string; url?: string; description?: string; enabled?: boolean }): Promise<XlbMcpServerRow>;
  patchMcpServer(name: string, req: { command?: string; url?: string; description?: string; enabled?: boolean }): Promise<XlbMcpServerRow>;
  removeMcpServer(name: string): Promise<{ ok: boolean }>;
  connectMcpServer(name: string): Promise<{ name: string; connected: boolean }>;
  disconnectMcpServer(name: string): Promise<{ name: string; connected: boolean }>;
  listSessions(): Promise<XlbSession[]>;
  createSession(req?: XlbSessionCreateReq): Promise<XlbSession>;
  getSession(sid: string): Promise<XlbSession>;
  sendChat(sid: string, message: string, slash?: boolean): Promise<{ started: boolean; sid: string }>;
  /** UI 快捷命令菜单（GET /api/extensions/ui-commands; 前端输入框 `/` 弹菜单单源; 2026-10-26 批 C: 行带 example/engine） */
  listCommands(): Promise<{ commands: XlbUiCommandRow[] }>;
  /**
   * CLI 全量命令目录（GET /api/extensions/ui-commands-catalog）: 后端懒导入
   * cli.command_panel 分组 + COMMAND_HELP, executable = 现有 UI_COMMANDS。
   * 失败静默返回 { groups: [] }（不阻塞聊天, 同 listCommands 惯例的降级口径）。
   */
  listCommandCatalog(): Promise<XlbCommandCatalog>;
  stop(sid: string): Promise<{ stopped: boolean }>;
  regenerate(sid: string): Promise<{ regenerated: boolean }>;
  patch(sid: string, req: XlbSessionPatchReq): Promise<XlbSession>;
  /** 2026-11-25: 会话 UI 软隐藏（= patch {hidden:true}; 隐藏≠删除, 后端数据保留, 仅从侧栏列表消失; GET 仍返回该会话） */
  hideSession(sid: string): Promise<XlbSession>;
  /** 2026-11-25: 恢复被隐藏会话（= patch {hidden:false}, hideSession 反向） */
  showSession(sid: string): Promise<XlbSession>;
  approve(sid: string, req: XlbApproveReq): Promise<{ approved: boolean; tool_call_id: string; decision: string }>;
  /** M1.7 provider 健康快照（UI 15s 轮询出健康灯） */
  providerHealth(): Promise<XlbProviderHealth>;
  /** M1.7 会话在飞后台子代理（活动抽屉, busy 期间 3s 轮询） */
  listSessionAgents(sid: string): Promise<XlbSessionAgents>;
  /** M3 插件市场（三通道插件列表；后端降级返回空表 + note） */
  listPlugins(): Promise<XlbPlugins>;
  /** M3 工具浏览（内置 + MCP 全表） */
  listTools(): Promise<XlbTools>;
  /** M3 模型 provider 矩阵（内置 + 插件桥接；可用性 = 凭据 env 在位） */
  listProviders(): Promise<XlbProviders>;
  /** 2026-12-10 第 4 部分：bot 档案家（GET /api/bots） */
  listBots(): Promise<XlbBots>;
  getBot(id: string): Promise<XlbBot>;
  createBot(req: XlbBotCreateReq): Promise<XlbBot>;
  patchBot(id: string, req: XlbBotPatchReq): Promise<XlbBot>;
  getBotMemory(id: string): Promise<{ id: string; content: string; chars: number }>;
  setBotMemory(id: string, content: string): Promise<{ id: string; chars: number }>;
  archiveBot(id: string): Promise<XlbBot>;
  restoreBot(id: string): Promise<XlbBot>;
  /** M3 配置的 MCP server（只读配置，不连接） */
  listMcp(): Promise<XlbMcp>;
  /** M3 Pulse：会话账本 + LLM 延迟聚合 */
  dashboard(): Promise<XlbDashboard>;
  /** bot 面板详情三项（系统提示词/技能/记忆）真数据摘要；失败降级空结构 */
  botContext(): Promise<XlbBotContext>;
  /** M3 DAG：最近 N 次 orchestrate 真实账本重建（账本无记录时 has_data=false） */
  orchestrate(limit?: number): Promise<XlbOrchestrate>;
  /** M3 DAG「查看全文」：单次 run 的账本行全文（ts/session_id 从 XlbOrchRun 原样回传） */
  orchestrateRun(ts: string, sessionId: string): Promise<XlbOrchRunFull>;
  /** cc-haha 只读画布：最近 N 次 JS 编排运行快照（agent_graph + script; 默认 3） */
  workflowRuns(limit?: number): Promise<XlbWorkflowRuns>;
  /** 任务#2 单会话工具步骤（账本 role=tool 行重建；无记录 → []） */
  toolSteps(sid: string): Promise<XlbToolStep[]>;
  /** BOT 大圈 P0 T2: 列出所有群 */
  listGroups(): Promise<XlbGroup[]>;
  /** 获取群详情（含消息流） */
  getGroup(gid: string): Promise<XlbGroupDetail>;
  /** 获取群消息（仅消息，不含群定义） */
  groupMessages(gid: string, limit?: number): Promise<XlbGroupMessage[]>;
  /** 发群消息（自动 @ 路由） */
  postGroupMessage(gid: string, text: string): Promise<{ message: XlbGroupMessage; targets: string[]; mode: string }>;
  /** 建群（成员 = 你的会话 sid；显示名走 member_names 落库） */
  createGroup(req: XlbGroupCreateReq): Promise<XlbGroup>;
  /** 删群（连同该群消息流） */
  deleteGroup(gid: string): Promise<{ ok: boolean }>;
  /* ── 外层循环（/goal · /loop）网页能力（GET/POST /api/goal-loop/*）── */
  /** 列出全部外层循环（新→旧）+ 驱动状态灯 */
  listLoops(): Promise<{ loops: XlbLoop[]; driver: XlbGoalLoopDriver }>;
  /** 取单循环全量状态（tasks/conditions/iteration/done/watch/pending/driver） */
  getLoop(loopId: string): Promise<XlbLoop & { pending: boolean; driver: XlbGoalLoopDriver }>;
  /** 建循环（start_loop + 落账本；run_now=true 时立即起一轮） */
  startLoop(req: XlbLoopStartReq): Promise<{ loop_id: string; started: boolean; ran_now: boolean; watch: boolean }>;
  /** 追加任务/条件；仍有 pending 时自动扩预算 + 重驱动 */
  addLoop(loopId: string, req: XlbLoopAddReq): Promise<{ loop_id: string; added_task: boolean; added_condition: boolean; restarted: boolean }>;
  /** 停止循环（exit_reason=user_stopped，done=true，落账本） */
  stopLoop(loopId: string): Promise<{ loop_id: string; exit_reason: string; done: boolean }>;
  /** 手动立即跑一轮（不受 watch 驱动开关限制） */
  tickLoop(loopId: string): Promise<{ loop_id: string; started: boolean }>;
  /** 驱动状态灯（enabled/running/env/interval_s） */
  goalLoopDriver(): Promise<XlbGoalLoopDriver>;
  /* ── 自动化（定时计划 + Webhook）── */
  listSchedules(): Promise<{ schedules: XlbSchedule[] }>;
  /** 调度器驱动状态（env/started） */
  scheduleDriver(): Promise<XlbScheduleDriver>;
  addSchedule(req: XlbScheduleAddReq): Promise<{ schedule_id: string; created: boolean }>;
  removeSchedule(sid: string): Promise<{ schedule_id: string; removed: boolean }>;
  enableSchedule(sid: string, enabled: boolean): Promise<{ schedule_id: string; enabled: boolean }>;
  listWebhooks(): Promise<{ webhooks: XlbWebhook[] }>;
  addWebhook(req: XlbWebhookAddReq): Promise<{ webhook_id: string; created: boolean }>;
  removeWebhook(wid: string): Promise<{ webhook_id: string; removed: boolean }>;
  enableWebhook(wid: string, enabled: boolean): Promise<{ webhook_id: string; enabled: boolean }>;
  /* ── 影子 git 快照/回滚（/api/checkpoints）── */
  listCheckpoints(sid?: string): Promise<{ checkpoints: XlbCheckpoint[] }>;
  createCheckpoint(req: { sid?: string; workdir?: string; label?: string }): Promise<{ checkpoint: XlbCheckpoint; created: boolean }>;
  diffCheckpoint(cid: string, req: { sid?: string; workdir?: string }): Promise<XlbCheckpointDiff>;
  restoreCheckpoint(cid: string, req: { sid?: string; workdir?: string; confirm: boolean }): Promise<{ checkpoint_id: string; restored: boolean }>;
  /* ── 实时画面（Browser Live / Screen Watch）── */
  liveStatus(channel?: string): Promise<XlbLiveStatus>;
  publishLiveFrame(req: { data: string; channel?: string; mime?: string; meta?: Record<string, unknown> }): Promise<XlbLiveBrowserStatus>;
  getLiveLock(): Promise<XlbLiveLock>;
  setLiveLock(locked: boolean, reason?: string): Promise<XlbLiveLock>;
  takeoverStatus(): Promise<XlbTakeoverStatus>;
  takeoverTake(owner?: string, reason?: string): Promise<XlbTakeoverStatus>;
  takeoverRelease(owner?: string): Promise<XlbTakeoverStatus>;
  getTargetWindow(): Promise<XlbTargetWindow>;
  setTargetWindow(req: { window_id: string; app?: string; title?: string; source?: string }): Promise<XlbTargetWindow>;
  clearTargetWindow(): Promise<XlbTargetWindow>;
  displayStatus(): Promise<XlbAgentDisplayStatus>;
  displayConfig(req: { display_id?: number; fps?: number }): Promise<XlbAgentDisplayStatus>;
  targetWindowCandidates(): Promise<{ windows: Array<{ window_id: string; app: string; title: string; accessible: boolean; visible: boolean }> }>;
  switchSpace(direction: "next" | "prev"): Promise<{ ok: boolean; direction: string; note: string }>;
  /**
   * 订阅 SSE 事件流。onEvent 收到解析后的事件；未知 type 原样透传（forward-compatible）。
   * onReconnect：EventSource 首次连接之外**每次**重连成功后触发 —— 小雷后端
   * sse_generator 不重放历史（断线期间已消费的 Queue 事件永久丢失），客户端靠
   * 此钩子做 getSession 对账恢复状态。
   * 返回 unsubscribe（断开 EventSource）。
   */
  subscribeEvents(sid: string, onEvent: XlbEventSink, hooks?: { onReconnect?: () => void }): () => void;
}

export function createXlbApi(): XlbSessionApi {
  const base = xlbApiBase();
  const api = {
    xlbOverview: () => json<any>("/api/xiaolei/overview"),
    xlbModelSelection: () => json<{ model: string; provider: string; display: string }>("/api/xiaolei/model-selection"),
    setXlbModelSelection: (model: string, provider = "") =>
      json<{ model: string; provider: string; display: string }>("/api/xiaolei/model-selection", {
        method: "POST", body: JSON.stringify({ model, provider }),
      }),
    xlbProfiles: () => json<any>("/api/xiaolei/profiles"),
    xlbDomain: (name: string, limit = 50) =>
      json<any>(`/api/xiaolei/domain/${encodeURIComponent(name)}?limit=${limit}`),
    xlbFile: (name: string, filename: string) =>
      json<any>(`/api/xiaolei/file/${encodeURIComponent(name)}/${encodeURIComponent(filename)}`),
    xlbEnvKeys: () => json<{ keys: string[]; total: number; note: string }>("/api/xiaolei/env-keys"),
    xlbAddFact: (userId: string, content: string, category = "fact") =>
      json<{ ok: boolean; facts: number }>(`/api/xiaolei/profiles/${encodeURIComponent(userId)}/facts`, {
        method: "POST", body: JSON.stringify({ content, category }),
      }),
    deviceStatus: () => json<XlbDeviceStatus>("/api/device/status"),
    listServers: () => json<XlbServerRow[]>("/api/device/servers"),
    addServer: (req: { name: string; url: string; code: string; device_id: string; scope?: string }) =>
      json<XlbServerRow & { token: string }>("/api/device/servers", { method: "POST", body: JSON.stringify(req) }),
    removeServer: (id: string) =>
      json<{ ok: boolean }>(`/api/device/servers/${encodeURIComponent(id)}`, { method: "DELETE" }),
    issuePairingCode: (deviceId: string, scope = "client") =>
      json<{ code: string; device_id: string; ttl_s: number }>("/api/device/pairing/code", {
        method: "POST", body: JSON.stringify({ device_id: deviceId, scope }),
      }),
    listDevices: () => json<{ devices: XlbDeviceRow[]; total: number }>("/api/device/devices"),
    exportBotPackage: (outputPath?: string) =>
      json<{ path: string; size: number }>("/api/device/package/export", {
        method: "POST", body: JSON.stringify({ output_path: outputPath ?? "" }),
      }),
    importBotPackage: (path: string) =>
      json<{ imported: number; skipped: number; errors: string[] }>("/api/device/package/import", {
        method: "POST", body: JSON.stringify({ package_path: path }),
      }),
    uploadAttachment: async (file: File) => {
      const form = new FormData();
      form.append("file", file);
      const res = await fetch(`${base}/api/upload`, { method: "POST", body: form });
      if (!res.ok) throw new Error(`上传失败: ${res.status} ${(await res.text()).slice(0, 120)}`);
      return await res.json() as { success: boolean; file_path: string; filename: string; file_size: number; message: string };
    },
    listMcpServers: () => json<{ servers: XlbMcpServerRow[]; total: number }>("/api/mcp-admin/servers"),
    addMcpServer: (req: { name: string; transport: string; command?: string; url?: string; description?: string; enabled?: boolean }) =>
      json<XlbMcpServerRow>("/api/mcp-admin/servers", { method: "POST", body: JSON.stringify(req) }),
    patchMcpServer: (name: string, req: { command?: string; url?: string; description?: string; enabled?: boolean }) =>
      json<XlbMcpServerRow>(`/api/mcp-admin/servers/${encodeURIComponent(name)}/patch`, { method: "POST", body: JSON.stringify(req) }),
    removeMcpServer: (name: string) =>
      json<{ ok: boolean }>(`/api/mcp-admin/servers/${encodeURIComponent(name)}`, { method: "DELETE" }),
    connectMcpServer: (name: string) =>
      json<{ name: string; connected: boolean }>(`/api/mcp-admin/servers/${encodeURIComponent(name)}/connect`, { method: "POST" }),
    disconnectMcpServer: (name: string) =>
      json<{ name: string; connected: boolean }>(`/api/mcp-admin/servers/${encodeURIComponent(name)}/disconnect`, { method: "POST" }),
    listSessions: () => json<XlbSession[]>("/api/sessions"),
    createSession: (req: XlbSessionCreateReq = {}) =>
      json<XlbSession>("/api/sessions", { method: "POST", body: JSON.stringify(req) }),
    getSession: (sid: string) => json<XlbSession>(`/api/sessions/${encodeURIComponent(sid)}`),
    sendChat: (sid: string, message: string, slash = false): Promise<{ started: boolean; sid: string }> =>
      json(`/api/sessions/${encodeURIComponent(sid)}/chat`, {
        method: "POST",
        body: JSON.stringify({ message, slash } satisfies XlbChatReq),
      }),
    listCommands: () => json<{ commands: XlbUiCommandRow[] }>("/api/extensions/ui-commands"),
    listCommandCatalog: async (): Promise<XlbCommandCatalog> => {
      try {
        return await json<XlbCommandCatalog>("/api/extensions/ui-commands-catalog");
      } catch {
        return { groups: [] }; // 降级: 面板显空表, 不阻塞聊天
      }
    },
    stop: (sid: string) => json<{ stopped: boolean }>(`/api/sessions/${encodeURIComponent(sid)}/stop`, { method: "POST" }),
    regenerate: (sid: string) => json<{ regenerated: boolean }>(`/api/sessions/${encodeURIComponent(sid)}/regenerate`, { method: "POST" }),
    patch: (sid: string, req: XlbSessionPatchReq) =>
      json<XlbSession>(`/api/sessions/${encodeURIComponent(sid)}/patch`, { method: "POST", body: JSON.stringify(req) }),
    // 2026-11-25: 隐藏/恢复薄包装（走同一 patch 端点, 语义化便于守卫与复用）
    hideSession: (sid: string) =>
      json<XlbSession>(`/api/sessions/${encodeURIComponent(sid)}/patch`, {
        method: "POST",
        body: JSON.stringify({ hidden: true } satisfies XlbSessionPatchReq),
      }),
    showSession: (sid: string) =>
      json<XlbSession>(`/api/sessions/${encodeURIComponent(sid)}/patch`, {
        method: "POST",
        body: JSON.stringify({ hidden: false } satisfies XlbSessionPatchReq),
      }),
    approve: (sid: string, req: XlbApproveReq) =>
      json<{ approved: boolean; tool_call_id: string; decision: string }>(
        `/api/sessions/${encodeURIComponent(sid)}/approve`,
        { method: "POST", body: JSON.stringify({ tool_call_id: req.tool_call_id, decision: req.decision ?? "allow" }) },
      ),
    providerHealth: () => json<XlbProviderHealth>("/api/providers/health"),
    listSessionAgents: (sid: string) =>
      json<XlbSessionAgents>(`/api/sessions/${encodeURIComponent(sid)}/agents`),
    listPlugins: () => json<XlbPlugins>("/api/extensions/plugins"),
    listTools: () => json<XlbTools>("/api/extensions/tools"),
    listProviders: () => json<XlbProviders>("/api/extensions/providers"),
    listMcp: () => json<XlbMcp>("/api/extensions/mcp"),
    dashboard: () => json<XlbDashboard>("/api/extensions/dashboard"),
    botContext: async () => {
      try {
        return await json<XlbBotContext>("/api/extensions/bot-context");
      } catch {
        // 降级：三项空结构，面板如实显示「未取到」而非假数据
        return {
          system_prompt: { available: false, chars: 0, lines: 0 },
          skills: { total: 0, names: [] },
          memory: { facts: 0, preferences: 0, recent: [] },
        };
      }
    },
    /* ── 2026-12-10 第 4 部分：bot 档案家（/api/bots; 后端 state_dir()/bots/）── */
    listBots: () => json<XlbBots>("/api/bots"),
    getBot: (id: string) => json<XlbBot>(`/api/bots/${encodeURIComponent(id)}`),
    createBot: (req: XlbBotCreateReq) =>
      json<XlbBot>("/api/bots", { method: "POST", body: JSON.stringify(req) }),
    patchBot: (id: string, req: XlbBotPatchReq) =>
      json<XlbBot>(`/api/bots/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(req) }),
    getBotMemory: (id: string) =>
      json<{ id: string; content: string; chars: number }>(`/api/bots/${encodeURIComponent(id)}/memory`),
    setBotMemory: (id: string, content: string) =>
      json<{ id: string; chars: number }>(`/api/bots/${encodeURIComponent(id)}/memory`, {
        method: "PUT",
        body: JSON.stringify({ content }),
      }),
    archiveBot: (id: string) =>
      json<XlbBot>(`/api/bots/${encodeURIComponent(id)}/archive`, { method: "POST" }),
    restoreBot: (id: string) =>
      json<XlbBot>(`/api/bots/${encodeURIComponent(id)}/restore`, { method: "POST" }),
    orchestrate: (limit = 3) =>
      json<XlbOrchestrate>(`/api/extensions/orchestrate?limit=${Math.max(1, Math.min(limit, 10))}`),
    orchestrateRun: (ts: string, sessionId: string) =>
      json<XlbOrchRunFull>(
        `/api/extensions/orchestrate/run?ts=${encodeURIComponent(ts)}&session_id=${encodeURIComponent(sessionId)}`,
      ),
    workflowRuns: (limit = 3) =>
      json<XlbWorkflowRuns>(`/api/extensions/workflow-runs?limit=${Math.max(1, Math.min(limit, 20))}`),
    toolSteps: (sid: string) =>
      json<XlbToolStep[]>(`/api/sessions/${encodeURIComponent(sid)}/tool-steps`),
    listGroups: () => json<XlbGroup[]>("/api/groups"),
    getGroup: (gid: string) => json<XlbGroupDetail>(`/api/groups/${encodeURIComponent(gid)}`),
    groupMessages: (gid: string, limit?: number) => json<XlbGroupMessage[]>(`/api/groups/${encodeURIComponent(gid)}/messages?limit=${limit ?? 200}`),
    postGroupMessage: (gid: string, text: string) => json<{ message: XlbGroupMessage; targets: string[]; mode: string }>(`/api/groups/${encodeURIComponent(gid)}/messages`, { method: "POST", body: JSON.stringify({ text }) }),
    createGroup: (req: XlbGroupCreateReq) => json<XlbGroup>("/api/groups", { method: "POST", body: JSON.stringify(req) }),
    deleteGroup: (gid: string) => json<{ ok: boolean }>(`/api/groups/${encodeURIComponent(gid)}`, { method: "DELETE" }),
    /* ── 外层循环（/goal · /loop）网页能力（/api/goal-loop/*）── */
    listLoops: () =>
      json<{ loops: XlbLoop[]; driver: XlbGoalLoopDriver }>("/api/goal-loop/loops"),
    getLoop: (loopId: string) =>
      json<XlbLoop & { pending: boolean; driver: XlbGoalLoopDriver }>(
        `/api/goal-loop/loops/${encodeURIComponent(loopId)}`,
      ),
    startLoop: (req: XlbLoopStartReq) =>
      json<{ loop_id: string; started: boolean; ran_now: boolean; watch: boolean }>(
        "/api/goal-loop/loops",
        { method: "POST", body: JSON.stringify(req) },
      ),
    addLoop: (loopId: string, req: XlbLoopAddReq) =>
      json<{ loop_id: string; added_task: boolean; added_condition: boolean; restarted: boolean }>(
        `/api/goal-loop/loops/${encodeURIComponent(loopId)}/add`,
        { method: "POST", body: JSON.stringify(req) },
      ),
    stopLoop: (loopId: string) =>
      json<{ loop_id: string; exit_reason: string; done: boolean }>(
        `/api/goal-loop/loops/${encodeURIComponent(loopId)}/stop`,
        { method: "POST" },
      ),
    tickLoop: (loopId: string) =>
      json<{ loop_id: string; started: boolean }>(
        `/api/goal-loop/loops/${encodeURIComponent(loopId)}/tick`,
        { method: "POST" },
      ),
    goalLoopDriver: () => json<XlbGoalLoopDriver>("/api/goal-loop/driver"),
    /* ── 自动化（定时计划 + Webhook）── */
    listSchedules: () => json<{ schedules: XlbSchedule[] }>("/api/schedule/schedules"),
    scheduleDriver: () => json<XlbScheduleDriver>("/api/schedule/driver"),
    addSchedule: (req: XlbScheduleAddReq) =>
      json<{ schedule_id: string; created: boolean }>("/api/schedule/schedules", {
        method: "POST", body: JSON.stringify(req),
      }),
    removeSchedule: (sid: string) =>
      json<{ schedule_id: string; removed: boolean }>(`/api/schedule/schedules/${encodeURIComponent(sid)}`, {
        method: "DELETE",
      }),
    enableSchedule: (sid: string, enabled: boolean) =>
      json<{ schedule_id: string; enabled: boolean }>(`/api/schedule/schedules/${encodeURIComponent(sid)}/enable?enabled=${enabled}`, {
        method: "POST",
      }),
    listWebhooks: () => json<{ webhooks: XlbWebhook[] }>("/api/webhook"),
    addWebhook: (req: XlbWebhookAddReq) =>
      json<{ webhook_id: string; created: boolean }>("/api/webhook", {
        method: "POST", body: JSON.stringify(req),
      }),
    removeWebhook: (wid: string) =>
      json<{ webhook_id: string; removed: boolean }>(`/api/webhook/${encodeURIComponent(wid)}`, {
        method: "DELETE",
      }),
    enableWebhook: (wid: string, enabled: boolean) =>
      json<{ webhook_id: string; enabled: boolean }>(`/api/webhook/${encodeURIComponent(wid)}/enable?enabled=${enabled}`, {
        method: "POST",
      }),
    /* ── 影子 git 快照/回滚（/api/checkpoints）── */
    listCheckpoints: (sid = "default_user") => json<{ checkpoints: XlbCheckpoint[] }>(`/api/checkpoints?sid=${encodeURIComponent(sid)}`),
    createCheckpoint: (req: { sid?: string; workdir?: string; label?: string }) => json<{ checkpoint: XlbCheckpoint; created: boolean }>("/api/checkpoints", {
      method: "POST", body: JSON.stringify(req),
    }),
    diffCheckpoint: (cid: string, req: { sid?: string; workdir?: string }) => json<XlbCheckpointDiff>(`/api/checkpoints/diff?cid=${encodeURIComponent(cid)}`, {
      method: "POST", body: JSON.stringify(req),
    }),
    restoreCheckpoint: (cid: string, req: { sid?: string; workdir?: string; confirm: boolean }) => json<{ checkpoint_id: string; restored: boolean }>(`/api/checkpoints/restore?cid=${encodeURIComponent(cid)}`, {
      method: "POST", body: JSON.stringify(req),
    }),
    /* ── 实时画面（Browser Live / Screen Watch）── */
    liveStatus: (channel = "default") => json<XlbLiveStatus>(`/api/live/status?channel=${encodeURIComponent(channel)}`),
    publishLiveFrame: (req: { data: string; channel?: string; mime?: string; meta?: Record<string, unknown> }) => json<XlbLiveBrowserStatus>("/api/live/browser/frame", {
      method: "POST", body: JSON.stringify(req),
    }),
    getLiveLock: () => json<XlbLiveLock>("/api/live/lock"),
    setLiveLock: (locked: boolean, reason = "") => json<XlbLiveLock>("/api/live/lock", {
      method: "POST", body: JSON.stringify({ locked, reason }),
    }),
    takeoverStatus: () => json<XlbTakeoverStatus>("/api/live/takeover"),
    takeoverTake: (owner = "web", reason = "") => json<XlbTakeoverStatus>("/api/live/takeover/take", {
      method: "POST", body: JSON.stringify({ owner, reason }),
    }),
    takeoverRelease: (owner = "web") => json<XlbTakeoverStatus>(`/api/live/takeover/release?owner=${encodeURIComponent(owner)}`, {
      method: "POST",
    }),
    getTargetWindow: () => json<XlbTargetWindow>("/api/live/target-window"),
    setTargetWindow: (req: { window_id: string; app?: string; title?: string; source?: string }) =>
      json<XlbTargetWindow>("/api/live/target-window", {
        method: "POST", body: JSON.stringify(req),
      }),
    clearTargetWindow: () => json<XlbTargetWindow>("/api/live/target-window/clear", { method: "POST" }),
    displayStatus: () => json<XlbAgentDisplayStatus>("/api/live/display/status"),
    displayConfig: (req: { display_id?: number; fps?: number }) => json<XlbAgentDisplayStatus>("/api/live/display/config", {
      method: "POST", body: JSON.stringify(req),
    }),
    targetWindowCandidates: () => json<{ windows: Array<{ window_id: string; app: string; title: string; accessible: boolean; visible: boolean }> }>("/api/live/target-window/candidates"),
    switchSpace: (direction: "next" | "prev") => json<{ ok: boolean; direction: string; note: string }>("/api/live/space/switch", {
      method: "POST", body: JSON.stringify({ direction }),
    }),
    subscribeEvents(sid: string, onEvent: XlbEventSink, hooks?: { onReconnect?: () => void }): () => void {
      const url = `${base}/api/sessions/${encodeURIComponent(sid)}/events`;
      const es = new EventSource(url);
      es.onmessage = (msg) => {
        let ev: unknown;
        try {
          ev = JSON.parse(msg.data);
        } catch {
          return; // keepalive / 非 JSON 帧
        }
        if (ev && typeof ev === "object" && "type" in ev) {
          onEvent(ev as XlbSseEvent);
        }
      };
      // 后端断流（进程重启/网络抖动）时自动重连是 EventSource 内建行为。
      // 但小雷后端 sse_generator 不重放历史：断线期间 Queue 已消费的事件永久丢失。
      // 第 2 次起每次 onopen 都是「重连」→ 触发 hooks.onReconnect 让上层 getSession 对账。
      let opened = 0;
      es.onopen = () => {
        opened += 1;
        if (opened > 1) hooks?.onReconnect?.();
      };
      return () => es.close();
    },
  };
  return api;
}

/* ── DAG 状态机实时监控 WebSocket（Phase 3，2026-11-18） ──
 * 前端消费 /api/extensions/dag-state/ws：
 *   首连推一次全量快照，之后按 DAGEvent 逐条推送增量；
 * 客户端用指数退避重连 + 30s 心跳保持连通。
 */

/** 节点状态变更事件（后端 DAGEvent 透传） */
export interface DagNodeStateChange {
  kind: string;      // node_done / checker_fail / verified / failed / queued / ready / ...
  node_id: string;
  payload: Record<string, unknown>;
  ts: number;
}

/** WebSocket 首连快照（dag_state_view 形状） */
export interface DagWsSnapshot {
  type: "snapshot";
  data: {
    has_data: boolean;
    source: string;
    note: string;
    states: Record<string, unknown>;
    roles: Record<string, unknown>;
    ready: string[];
    queued: string[];
    tickets: Record<string, unknown>;
    arbitrations: Record<string, unknown>;
    budget_view: Record<string, unknown>;
    transition_count: number;
    is_terminal: boolean;
    run_id: string;
  };
}

/** WebSocket 增量事件 */
export interface DagWsEvent {
  type: "event";
  event: DagNodeStateChange;
}

export type DagWsMessage = DagWsSnapshot | DagWsEvent;

/** ws 基址：http→ws, https→wss，同源则按 location 协议 */
function xlbWsBase(): string {
  const base = xlbApiBase();
  if (base) return base.replace(/^http/, "ws");
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}`;
}

/** DAG 状态机实时 WebSocket Hook（指数退避重连 + 30s 心跳）。
 *  runId 给定时，调用方自行按 event 字段/当前 run 过滤；本 hook 只负责连通与收发。
 *  返回：{ connected, reconnecting, lastEvent, send, reconnect }
 */

/**
 * WebSocket重连配置
 */
const MAX_RECONNECT_ATTEMPTS = 10; // 最大重试次数
const RECONNECT_DELAY_BASE = 1000; // 基础延迟1秒

export function useDagWs(
  runId?: string,
  onMessage?: (msg: DagWsMessage) => void
): {
  connected: boolean;
  reconnecting: boolean;
  lastEvent: DagNodeStateChange | null;
  send: (data: unknown) => void;
  reconnect: () => void;
} {
  const [connected, setConnected] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);
  const [lastEvent, setLastEvent] = useState<DagNodeStateChange | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const heartbeatRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const attemptRef = useRef(0);
  const onMessageRef = useRef(onMessage);
  onMessageRef.current = onMessage;

  const clearTimers = () => {
    if (reconnectRef.current) {
      clearTimeout(reconnectRef.current);
      reconnectRef.current = null;
    }
    if (heartbeatRef.current) {
      clearInterval(heartbeatRef.current);
      heartbeatRef.current = null;
    }
  };

  const connect = useCallback(() => {
    clearTimers();
    const url = `${xlbWsBase()}/api/extensions/dag-state/ws`;
    const ws = new WebSocket(url);
    wsRef.current = ws;
    let settled = false;
    ws.onopen = () => {
      settled = true;
      setConnected(true);
      setReconnecting(false);
      attemptRef.current = 0;
      heartbeatRef.current = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) ws.send("ping");
      }, 30000);
    };
    ws.onmessage = (evt) => {
      let data: DagWsMessage;
      try {
        data = JSON.parse(evt.data);
      } catch {
        return;
      }
      if (data.type === "event") setLastEvent(data.event);
      onMessageRef.current?.(data);
    };
    ws.onclose = () => {
      if (settled) setConnected(false);
      clearTimers();
      wsRef.current = null;

      // 检查是否超过最大重试次数
      if (attemptRef.current >= MAX_RECONNECT_ATTEMPTS) {
        setReconnecting(false);
        // TODO: 这里应该调用某个显示错误提示的函数，暂时使用console.error
        console.error(`WebSocket连接失败：已重试 ${attemptRef.current} 次后放弃`);
        return;
      }

      // 指数退避重连：1s → 2s → 4s … 封顶 30s
      const delay = Math.min(RECONNECT_DELAY_BASE * 2 ** attemptRef.current, 30000);
      attemptRef.current += 1;
      setReconnecting(true);
      reconnectRef.current = setTimeout(connect, delay);
    };
    ws.onerror = () => {
      ws.close();
    };
  }, [clearTimers]);

  useEffect(() => {
    connect();
    return () => {
      clearTimers();
      wsRef.current?.close();
      wsRef.current = null;
    };
  }, [runId, connect]);

  const send = useCallback((data: unknown) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) wsRef.current.send(JSON.stringify(data));
  }, []);

  const reconnect = useCallback(() => {
    attemptRef.current = 0;
    connect();
  }, [connect]);

  return { connected, reconnecting, lastEvent, send, reconnect };
}

/* ── 实时画面 WebSocket hooks（2026-11-26，对标 OMB live stream relay）──
 * 与 useDagWs 同款指数退避重连 + 同源 ws 基址；两条通道：
 *   browser/ws → 逐帧 LiveFrame；lock/ws → 人机互斥锁状态变化。
 */
function useLiveWs(path: string, onMessage: (data: unknown) => void): { connected: boolean } {
  const [connected, setConnected] = useState(false);
  const onMessageRef = useRef(onMessage);
  onMessageRef.current = onMessage;

  useEffect(() => {
    let ws: WebSocket | null = null;
    let settled = false;
    let attempt = 0;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let disposed = false;

    const connect = () => {
      if (disposed) return;
      ws = new WebSocket(`${xlbWsBase()}${path}`);
      ws.onopen = () => {
        settled = true;
        attempt = 0;
        setConnected(true);
      };
      ws.onmessage = (evt) => {
        try {
          onMessageRef.current(JSON.parse(evt.data));
        } catch {
          /* 非 JSON 帧忽略 */
        }
      };
      ws.onclose = () => {
        if (settled) setConnected(false);
        if (disposed) return;
        const delay = Math.min(RECONNECT_DELAY_BASE * 2 ** attempt, 30000);
        attempt += 1;
        timer = setTimeout(connect, delay);
      };
      ws.onerror = () => ws?.close();
    };

    connect();
    return () => {
      disposed = true;
      if (timer) clearTimeout(timer);
      ws?.close();
    };
  }, [path]);

  return { connected };
}

/** Browser Live：订阅 CDP 截图帧（首帧即快照，之后逐帧）。 */
export function useLiveFrameWs(
  channel: string,
  onFrame: (frame: XlbLiveFrame) => void,
): { connected: boolean } {
  return useLiveWs(
    `/api/live/browser/ws?channel=${encodeURIComponent(channel)}`,
    (data) => {
      if (data && typeof data === "object" && (data as { type?: string }).type === "frame") {
        onFrame(data as XlbLiveFrame);
      }
    },
  );
}

/** Screen Watch：订阅人机互斥锁状态。 */
export function useLiveLockWs(onLock: (lock: XlbLiveLock) => void): { connected: boolean } {
  return useLiveWs("/api/live/lock/ws", (data) => {
    if (data && typeof data === "object" && (data as { type?: string }).type === "lock") {
      const { locked, reason, since } = data as { locked: boolean; reason: string; since: number | null };
      onLock({ locked, reason, since });
    }
  });
}

/**
 * 浏览器接管 WS：把人的鼠标/键盘事件送到后端注入 agent 浏览器。
 * 返回 send(msg)（未连接时静默丢弃）与 connected。
 */
export function useTakeoverWs(owner: string, onStatus?: (s: XlbTakeoverStatus) => void): {
  connected: boolean;
  send: (msg: Record<string, unknown>) => void;
} {
  const [connected, setConnected] = useState(false);
  const wsRef = useRef<WebSocket | null>(null);
  const onStatusRef = useRef(onStatus);
  onStatusRef.current = onStatus;

  useEffect(() => {
    let ws: WebSocket | null = null;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;

    const connect = () => {
      if (disposed) return;
      ws = new WebSocket(`${xlbWsBase()}/api/live/takeover/ws?owner=${encodeURIComponent(owner)}`);
      wsRef.current = ws;
      ws.onopen = () => { setConnected(true); attempt = 0; };
      ws.onmessage = (evt) => {
        try {
          const data = JSON.parse(evt.data);
          if (data?.type === "status") onStatusRef.current?.(data as XlbTakeoverStatus);
        } catch { /* ignore */ }
      };
      ws.onclose = () => {
        setConnected(false);
        if (disposed) return;
        attempt += 1;
        timer = setTimeout(connect, Math.min(1000 * 2 ** Math.min(attempt, 4), 15000));
      };
      ws.onerror = () => ws?.close();
    };
    connect();
    return () => {
      disposed = true;
      if (timer) clearTimeout(timer);
      ws?.close();
      wsRef.current = null;
    };
  }, [owner]);

  const send = useCallback((msg: Record<string, unknown>) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg));
  }, []);

  return { connected, send };
}
