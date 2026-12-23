/**
 * xlb-bot-panel — bot 信息侧滑面板（2026-10-28 loop 批 14 新建, 批 15 升级 tabs, 批 16 接 bot 档案）。
 *
 * 皮源（只读快照 @2026-10-28）:
 *   ui/omb/src/components/BotSettingsDialog.tsx L164-170 ——
 *     aside.animate-panel-in absolute z-40 flex h-full flex-col border-l border-hairline/40 bg-panel
 *     （右侧全高滑入, panel-in 0.24s 缓动）
 *   ui/omb/src/components/bot-panel/PanelShell.tsx hero（flex flex-col items-center text-center + 76px 头像）
 *     + L155-168 导航 tabs（role=tablist + pill 行: rounded-full px-[13px] py-1.5 text-[13.5px],
 *     选中 bg-ink/[0.07] font-medium text-ink, 未选 text-ink-secondary hover:text-ink）
 * 壳版口径（用户拍板 2026-10-28）：
 *   批 14: 「目前有的先对应弄上去」——只上壳有后端的项, 系统提示词/技能/记忆 → 「暂未开放」灰行如实列。
 *   批 15: 「导航栏和它所对应的功能还是太少了」+「JS 编排就在这里面那个导航栏里面,
 *     它就可以显示这个在这个机器人所对应的对话里面, 它这个是怎么编排的」→ OMB 四 tab 形态:
 *     详情 / 扩展 / JS 编排 / 设置; 其中 **JS 编排 tab = per-对话口径**:
 *       - JS 编排运行 = /api/extensions/workflow-runs 快照（agent 自写 JS 的真实执行图,
 *         XlbWorkflowRun.session_id 可选 —— 旧快照无会话归属, 如实列「未归属会话（旧快照）」组, 不硬配）;
 *       - orchestrate 账本行 = /api/extensions/orchestrate（XlbOrchRun.session_id 必有, 按当前会话过滤）。
 *   批 16（2026-10-29, 用户拍板方案 A）: 面板跟「active 会话归属的 bot」走（bot prop）——
 *     hero 内置小雷 = XlbMaus 星舰（壳身份）, 用户 bot = hue 渐变圆（XlbBotAvatar）;
 *     设置 tab 分两路: user bot = 档案编辑（名字/头像色/系统提示词/模型绑定/权限倾向）+ 两步确认归档
 *       （皮 = OMB ArchivedBotsPanel botConfirmCopy; 2026-11-25 删除改归档: 档案移 xlb-archived-bots-v1 可恢复,
 *       名下会话回落小雷桶但本体保留, 壳 archiveBot 处理）;
 *       内置小雷 = 档案面只读灰区（名字锁/不可删）, 批 14 已有真功能（模型 /patch + auto_approve）保留;
 *     系统提示词/权限倾向 旁灰注「档案 · 执行层不读（B 记案）」, 模型绑定 = 新会话 /patch 真后端。
 *     2026-11-24: 内置小雷详情区原「暂未开放（系统提示词/技能/记忆 后端未接）」改为接真数据
 *     —— GET /api/extensions/bot-context 聚合摘要（提示词大小/技能数/记忆条数+摘要）。
 *   2026-12-10（用户拍板「不想让它做覆盖，分成三块区域」）: 面板从壳顶层 absolute 覆盖层
 *     → 壳 flex 行静态第三列（sidebar | main | bot panel; OMB ActivityPanel/NotificationsPanel 同款
 *     max-md:absolute 回落, 桌面不再盖主区）; 扩展 tab 从只读计数 → 内联真数据列表
 *     （插件/MCP/工具 三组 ExtGroup 折叠, 数据 = refresh 已拉的行, 跳全量按钮保留为次级入口）。
 *   2026-12-10 第 4 部分 P0（用户拍板同步 OMB bot 档案能力 + Memory.md + 云电脑面）:
 *     设置 tab 档案面接后端档案家 /api/bots（state_dir()/bots/<id>.json + <id>.memory.md;
 *     内置小雷 id="xlb" 懒建）—— 系统提示词/权限/模型 真数据行 + 执行环境（云电脑:
 *     本机/云·box·机器名）行 + 长期记忆 MEMORY.md 编辑块（BotMemoryEditor → 壳 saveBotMemory
 *     双写 壳 ls + /api/bots/{id}/memory）; 旧「未设置（内置 · 只读）」stub 退役。
 *     壳侧 localStorage 降为离线镜像（档案未同步时 UI 如实注）。
 * 开关/数据：壳自持（同 xlb-apps-panel 口径）——打开即拉数、Esc 关；无 scrim（OMB aside 同款, 左区可点）。
 */
import { useCallback, useEffect, useState } from "react";
import { Archive, Braces, ChevronDown, ChevronRight, GitBranch, Loader2, Puzzle, Server, Workflow, Wrench, X } from "lucide-react";
import { XlbModelChip } from "./xlb-model-chip";
import {
  BOT_AVATAR_IMAGES,
  XLB_BOT_PERMISSIONS,
  XlbBotAvatar,
  computerLabel,
  type XlbBotProfile,
} from "./xlb-bot-profiles";
import { xlbApiBase, type XlbBot, type XlbBotContext, type XlbMcp, type XlbOrchRun, type XlbOrchestrate, type XlbPlugins, type XlbProviderRow, type XlbSessionApi, type XlbTools, type XlbWorkflowRun, type XlbWorkflowRuns } from "./xlb-api";
import { wfStatusCounts, wfStatusMeta } from "./xlb-views/WfView";
import type { XlbSession } from "../../../xiaolei-protocol/protocol";

type BotPanelApi = Pick<XlbSessionApi, "listPlugins" | "listMcp" | "listTools" | "workflowRuns" | "orchestrate" | "botContext" | "listBots" | "getBotMemory" | "setBotMemory" | "patchBot">;
type BotPatch = (req: { model?: string; auto_approve?: boolean }) => void;
/** 2026-10-29 loop 批 16: user bot 档案可改面（名字/头像/系统提示词/模型绑定/权限倾向） */
type BotArchivePatch = Partial<Pick<XlbBotProfile, "name" | "avatar" | "model" | "systemPrompt" | "hue" | "permission">>;
/** 2026-10-28 loop 批 15: 四 tab（OMB Details/Library/电脑/设置 的壳对应物, 只上壳有后端的） */
type BotTab = "details" | "library" | "wf" | "settings";
const BOT_TABS: Array<{ id: BotTab; label: string }> = [
  { id: "details", label: "详情" },
  { id: "library", label: "扩展" },
  { id: "wf", label: "JS 编排" },
  { id: "settings", label: "设置" },
];

/** 2026-12-10: 扩展只读真数据（用户「看不到那些配置」→ refresh 拉的行直接内联渲染, 不只留计数） */
interface ExtData {
  plugins: XlbPlugins;
  mcp: XlbMcp;
  tools: XlbTools;
}

/** 扩展分组折叠（插件 / MCP / 工具; 展开态本地, 组标题带真实计数, note 降级信息随组带） */
function ExtGroup({ title, count, note, defaultOpen = false, children }: { title: string; count: number; note?: string; defaultOpen?: boolean; children: React.ReactNode }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className="rounded-lg border border-hairline/40 bg-control/40">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-raised/40"
        style={{ border: "none", cursor: "pointer", background: "transparent" }}
      >
        <span className="min-w-0 flex-1 truncate text-[13px] font-medium text-ink">
          {title} <span className="text-[11px] font-normal tabular-nums text-ink-tertiary">({count})</span>
        </span>
        {open ? <ChevronDown size={13} className="shrink-0 text-ink-tertiary" aria-hidden="true" /> : <ChevronRight size={13} className="shrink-0 text-ink-tertiary" aria-hidden="true" />}
      </button>
      {open && (
        <div className="flex flex-col gap-0.5 px-2 pb-2">
          {note && <div className="text-[11px] text-ink-tertiary">{note}</div>}
          {children}
        </div>
      )}
    </div>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="mt-5">
      <h3 className="mb-1.5 px-2 text-[12px] font-semibold tracking-wide text-ink-secondary">{title}</h3>
      <div className="flex flex-col gap-1">{children}</div>
    </section>
  );
}

function Row({ label, value, hint }: { label: string; value: React.ReactNode; hint?: string }) {
  return (
    <div className="flex items-center justify-between gap-3 rounded-lg px-2 py-1.5">
      <span className="shrink-0 text-[13px] text-ink-secondary">{label}</span>
      <span className="min-w-0 truncate text-right text-[13px] font-medium text-ink" title={hint}>
        {value}
      </span>
    </div>
  );
}

/** 「暂未开放」灰行（OMB "No instructions yet" 语义: 如实声明, 非可点内容） */
function PendingRow({ name }: { name: string }) {
  return (
    <div className="flex items-center justify-between gap-3 rounded-lg px-2 py-1.5 opacity-60">
      <span className="text-[13px] text-ink-tertiary">{name}</span>
      <span className="shrink-0 text-[12px] text-ink-tertiary">后端未接</span>
    </div>
  );
}

/** JS 编排单条 wf 快照卡（批 15: per-对话; 节点紧凑列表 + 状态点 + 进度条 + JS 源码折叠, 只读） */
function WfRunCard({ run, defaultOpen }: { run: XlbWorkflowRun; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen ?? true);
  const [showScript, setShowScript] = useState(false);
  const nodes = run.agent_graph?.nodes ?? [];
  const edges = run.agent_graph?.edges ?? [];
  const counts = wfStatusCounts(nodes);
  return (
    <div className="rounded-lg border border-hairline/40 bg-control/40">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-raised/40"
        style={{ border: "none", cursor: "pointer", background: "transparent" }}
      >
        <Workflow size={14} className="shrink-0 text-ink-secondary" aria-hidden="true" />
        <span className="min-w-0 flex-1 truncate text-[13px] font-medium text-ink">{run.label || "未命名编排"}</span>
        <span className={"shrink-0 text-[11px] " + (run.success ? "text-success" : "text-danger")}>
          {run.success ? "✓" : "✗"}
        </span>
        <span className="shrink-0 text-[11px] tabular-nums text-ink-tertiary">
          {counts.done}/{counts.total}
        </span>
        {open ? <ChevronDown size={13} className="shrink-0 text-ink-tertiary" aria-hidden="true" /> : <ChevronRight size={13} className="shrink-0 text-ink-tertiary" aria-hidden="true" />}
      </button>
      {open && (
        <div className="px-2 pb-2">
          <div className="mb-1.5 text-[11px] text-ink-tertiary">
            {run.elapsed != null ? `${run.elapsed}s · ` : ""}
            {run.session_id ? `会话 …${run.session_id.slice(-6)} · ` : ""}
            {edges.length > 0 ? `${edges.length} 条依赖边 · ` : "全并行 · "}
            agent 自写 JS 的真实执行图（只读）
            {run.error && <span className="text-danger"> · {run.error}</span>}
          </div>
          {nodes.length === 0 && <div className="text-[12px] text-ink-tertiary">0 节点（脚本未调用 agent() 或图收集为空）</div>}
          <div className="flex flex-col gap-1">
            {nodes.map((n, i) => {
              const meta = wfStatusMeta(n.status);
              return (
                <div key={`${n.label}-${i}`} className="flex items-center gap-2">
                  <span
                    aria-hidden="true"
                    style={{ width: 6, height: 6, borderRadius: 999, background: meta.barColor, flexShrink: 0 }}
                  />
                  <code className="min-w-0 flex-1 truncate text-[12px] text-ink" title={n.prompt}>{n.label}</code>
                  {n.model && <span className="shrink-0 text-[10px] text-ink-tertiary">{n.model.split("/").pop()}</span>}
                  <span style={{ width: 56, height: 4, borderRadius: 999, background: "var(--color-inset)", overflow: "hidden", flexShrink: 0 }}>
                    <span style={{ display: "block", height: "100%", width: `${meta.barPct}%`, background: meta.barColor, borderRadius: 999 }} />
                  </span>
                  <span className="w-10 shrink-0 text-right text-[10.5px] text-ink-tertiary">{meta.label}</span>
                </div>
              );
            })}
          </div>
          {run.script && (
            <div className="mt-1.5">
              <button
                type="button"
                onClick={() => setShowScript((v) => !v)}
                className="inline-flex items-center gap-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
              >
                <Braces size={12} aria-hidden="true" />
                {showScript ? "收起 JS 源码" : "查看 JS 源码"}
              </button>
              {showScript && (
                <pre
                  className="mt-1.5 overflow-auto rounded-lg border border-hairline/40 bg-inset/50 p-2 text-[11px] leading-[16px] text-ink-secondary"
                  style={{ maxHeight: 240, fontFamily: "ui-monospace, monospace" }}
                >
                  {run.script}
                </pre>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/** orchestrate 账本行（per-会话; 任务 compact 列表 + 依赖边注脚 + 全文折叠, 只读） */
function OrchRunCard({ run }: { run: XlbOrchRun }) {
  const [open, setOpen] = useState(false);
  const [showFull, setShowFull] = useState(false);
  const [full, setFull] = useState<string | null>(null);
  const [fullErr, setFullErr] = useState<string | null>(null);
  return (
    <div className="rounded-lg border border-hairline/40 bg-control/40">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-raised/40"
        style={{ border: "none", cursor: "pointer", background: "transparent" }}
      >
        <GitBranch size={14} className="shrink-0 text-ink-secondary" aria-hidden="true" />
        <span className="min-w-0 flex-1 truncate text-[13px] font-medium text-ink" title={run.task}>
          {run.task || "orchestrate"}
        </span>
        <span className={"shrink-0 text-[11px] " + (run.success ? "text-success" : "text-danger")}>{run.success ? "✓" : "✗"}</span>
        <span className="shrink-0 text-[11px] tabular-nums text-ink-tertiary">{run.tasks.length} 任务</span>
        {open ? <ChevronDown size={13} className="shrink-0 text-ink-tertiary" aria-hidden="true" /> : <ChevronRight size={13} className="shrink-0 text-ink-tertiary" aria-hidden="true" />}
      </button>
      {open && (
        <div className="px-2 pb-2">
          <div className="mb-1.5 text-[11px] text-ink-tertiary">
            {run.ts ? `${run.ts.slice(0, 16)} · ` : ""}
            {run.edges.length > 0
              ? `${run.edges.length} 条依赖边${run.deps_known === false ? "（账本未落 deps, 按无边铺）" : ""} · `
              : "全并行 · "}
            {run.declared && run.declared.length > 0 ? `声明 ${run.declared.length} 任务 · ` : ""}
            账本 role=tool 行重建（只读）
          </div>
          <div className="flex flex-col gap-1">
            {run.tasks.map((t, i) => {
              const meta = wfStatusMeta(t.state);
              return (
                <div key={i} className="flex items-center gap-2">
                  <span aria-hidden="true" style={{ width: 6, height: 6, borderRadius: 999, background: meta.barColor, flexShrink: 0 }} />
                  <span className="min-w-0 flex-1 truncate text-[12px] text-ink" title={t.summary}>{t.id}</span>
                  <span className="shrink-0 text-[10.5px] text-ink-tertiary">{meta.label}</span>
                </div>
              );
            })}
            {run.tasks.length === 0 && <div className="text-[12px] text-ink-tertiary">0 任务</div>}
          </div>
          <div className="mt-1.5">
            <button
              type="button"
              onClick={() => {
                if (full !== null) { setShowFull((v) => !v); return; }
                setShowFull(true);
                import("./xlb-api").then(({ createXlbApi }) =>
                  createXlbApi().orchestrateRun(run.ts, run.session_id)
                ).then((r) => setFull(r.found ? r.content : `账本行未找到${r.note ? `（${r.note}）` : ""}`)).catch((e: unknown) => setFullErr(e instanceof Error ? e.message : "全文加载失败"));
              }}
              className="inline-flex items-center gap-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
            >
              <Braces size={12} aria-hidden="true" />
              {showFull ? "收起账本全文" : "查看账本全文"}
            </button>
            {showFull && full !== null && (
              <pre
                className="mt-1.5 overflow-auto rounded-lg border border-hairline/40 bg-inset/50 p-2 text-[11px] leading-[16px] text-ink-secondary"
                style={{ maxHeight: 200, fontFamily: "ui-monospace, monospace", whiteSpace: "pre-wrap" }}
              >
                {full}
              </pre>
            )}
            {fullErr && <div role="alert" className="mt-1.5 text-[11px] text-danger">{fullErr}</div>}
          </div>
        </div>
      )}
    </div>
  );
}

/**
 * 2026-10-29 loop 批 16: user bot 档案编辑（方案 A · 壳侧 localStorage）。
 * 名字/模型绑定/系统提示词 = 草稿 + Save pill 提交；头像色/权限倾向 = 即点即存。
 * 灰注如实：系统提示词/权限倾向 执行层不读（B 记案）；模型绑定例外 —— 该 bot 名下新会话 /patch 落库。
 */
function BotProfileEditor({ bot, onSave }: { bot: XlbBotProfile; onSave: (patch: BotArchivePatch) => void }) {
  // 草稿随 bot.id key 复位（壳 <BotProfileEditor key={bot.id} />）
  const [name, setName] = useState(bot.name);
  const [model, setModel] = useState(bot.model ?? "");
  const [prompt, setPrompt] = useState(bot.systemPrompt ?? "");

  const nameDirty = name.trim() !== bot.name;
  const modelDirty = model.trim() !== (bot.model ?? "");
  const promptDirty = prompt.trim() !== (bot.systemPrompt ?? "");

  return (
    <div className="flex flex-col gap-2.5 px-2">
      <div>
        <div className="flex items-center justify-between gap-2">
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            aria-label="机器人名字"
            className="w-full rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 text-[13px] text-ink focus:border-focus focus:outline-none"
          />
          {nameDirty && (
            <button
              type="button"
              data-xlb-bot-save="name"
              onClick={() => name.trim() && onSave({ name: name.trim() })}
              className="shrink-0 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
            >
              保存
            </button>
          )}
        </div>
      </div>

      {/* 头像（数字人图片选择器, 即点即存） */}
      <div>
        <div className="text-[12px] font-medium text-ink-secondary">头像</div>
        <div className="mt-1.5 flex flex-wrap gap-2" data-xlb-bot-avatar>
          {BOT_AVATAR_IMAGES.map((img) => (
            <button
              key={img.src}
              type="button"
              aria-label={`头像 ${img.label}`}
              title={img.label}
              aria-pressed={bot.avatar === img.src}
              data-xlb-bot-avatar-option
              onClick={() => bot.avatar !== img.src && onSave({ avatar: img.src })}
              className={"size-5 rounded-lg border transition-all " + (bot.avatar === img.src ? "ring-2 ring-accent ring-offset-1 border-accent" : "border-hairline/50 hover:border-accent/50")}
              style={{ cursor: "pointer", background: "transparent" }}
            >
              <img
                src={img.src}
                alt={img.label}
                className="rounded-lg size-5 object-cover"
                style={{ display: "block", width: "100%", height: "100%" }}
              />
            </button>
          ))}
        </div>
      </div>

      {/* 系统提示词（档案 · 执行层不读） */}
      <div>
        <div className="text-[12px] font-medium text-ink-secondary">
          系统提示词 <span className="text-ink-tertiary">（档案 · 执行层不读）</span>
        </div>
        <div className="mt-1.5 flex items-start gap-2">
          <textarea
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            rows={2}
            placeholder="可选：这个机器人的口吻 / 人设"
            className="w-full resize-none rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 text-[13px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
          />
          {promptDirty && (
            <button
              type="button"
              data-xlb-bot-save="prompt"
              onClick={() => onSave({ systemPrompt: prompt.trim() || undefined })}
              className="shrink-0 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
            >
              保存
            </button>
          )}
        </div>
      </div>

      {/* 模型绑定（新会话 /patch 落库 · 真后端） */}
      <div>
        <div className="text-[12px] font-medium text-ink-secondary">
          模型绑定 <span className="text-ink-tertiary">（该 bot 名下新会话 /patch 落库 · 可选）</span>
        </div>
        <div className="mt-1.5 flex items-center gap-2">
          <input
            value={model}
            onChange={(e) => setModel(e.target.value)}
            placeholder="模型名 / 路由关键字，留空 = 默认"
            className="w-full rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 font-mono text-[12.5px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
          />
          {modelDirty && (
            <button
              type="button"
              data-xlb-bot-save="model"
              onClick={() => onSave({ model: model.trim() || undefined })}
              className="shrink-0 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
            >
              保存
            </button>
          )}
        </div>
      </div>

      {/* 权限倾向（档案 · 即点即存） */}
      <div>
        <div className="text-[12px] font-medium text-ink-secondary">
          权限倾向 <span className="text-ink-tertiary">（档案 · 执行层不读）</span>
        </div>
        <div className="mt-1.5 flex gap-1.5" role="radiogroup" aria-label="权限倾向" data-xlb-bot-perm>
          {XLB_BOT_PERMISSIONS.map((c) => (
            <button
              key={c.value}
              type="button"
              role="radio"
              aria-checked={(bot.permission ?? "ask-first") === c.value}
              onClick={() => c.value !== (bot.permission ?? "ask-first") && onSave({ permission: c.value })}
              className={
                "rounded-full border px-2.5 py-1 text-[12px] transition-colors " +
                ((bot.permission ?? "ask-first") === c.value ? "border-accent bg-control/60 text-ink" : "border-hairline/50 text-ink-secondary hover:bg-raised")
              }
              style={{ cursor: "pointer", background: (bot.permission ?? "ask-first") === c.value ? undefined : "transparent" }}
            >
              {c.label}
            </button>
          ))}
        </div>
      </div>

      <div className="text-[11.5px] leading-[16px] text-ink-tertiary">
        档案存壳侧 localStorage（xlb-bots-v1）。系统提示词 / 权限倾向执行层不读（B 记案：档案进 8001、执行层按 bot 装配, 留后）；模型绑定例外 —— 真后端 /patch。
      </div>
    </div>
  );
}

/** 2026-10-29 loop 批 16: user bot 删除面 → 2026-11-25 归档（OMB ArchivedBotsPanel 两步确认皮: danger 卡 + 回落说明） */
function BotDeleteSection({ bot, onConfirm }: { bot: XlbBotProfile; onConfirm: () => void }) {
  const [confirming, setConfirming] = useState(false);
  return (
    <div className="flex flex-col gap-2 px-2">
      {confirming ? (
        <div data-xlb-bot-delete className="rounded-lg border border-danger/40 bg-danger/10 p-3">
          <div className="flex items-center gap-2 text-[13px] font-medium text-danger">
            <Archive size={14} aria-hidden="true" />
            归档 {bot.name}？
          </div>
          <div className="mt-1 text-[12px] leading-[16px] text-ink-secondary">
            它名下的会话会回落小雷桶（不删除会话本体, 数据保留）；档案移入「＋ 菜单 › 已归档机器人」, 可随时恢复。
          </div>
          <div className="mt-2.5 flex items-center justify-end gap-2">
            <button
              type="button"
              onClick={() => setConfirming(false)}
              className="rounded-lg px-3 py-1.5 text-[13px] text-ink-secondary hover:bg-raised"
              style={{ border: "none", cursor: "pointer", background: "transparent" }}
            >
              取消
            </button>
            <button
              type="button"
              data-xlb-bot-delete-confirm
              onClick={() => {
                onConfirm();
              }}
              className="rounded-lg bg-danger px-3 py-1.5 text-[13px] font-medium text-white"
              style={{ border: "none", cursor: "pointer" }}
            >
              确认归档
            </button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          data-xlb-bot-delete
          onClick={() => setConfirming(true)}
          className="flex w-full items-center justify-between gap-3 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-raised/40"
          style={{ border: "none", cursor: "pointer", background: "transparent" }}
        >
          <span className="flex items-center gap-2 text-[13px] text-danger">
            <Archive size={14} aria-hidden="true" /> 归档机器人 {bot.name}
          </span>
          <span className="text-[11px] text-ink-tertiary">两步确认</span>
        </button>
      )}
    </div>
  );
}

/** 2026-12-10 第 4 部分 P0: 长期记忆编辑块（MEMORY.md 语义 —— 与档案人设成对, 执行层注入上限 3000 字）。
 *  内容 = 后端档案家 <id>.memory.md（getBotMemory 取; 后端不可达 → 壳侧 bot.memory 兜底）;
 *  保存走 onMemorySave → 壳 saveBotMemory（壳 localStorage + api.setBotMemory 双写）。 */
function BotMemoryEditor({
  bot,
  arch,
  initial,
  onMemorySave,
}: {
  bot: XlbBotProfile;
  arch: XlbBot | null;
  initial: string;
  onMemorySave: (content: string) => void;
}) {
  const [text, setText] = useState(initial);
  const [saved, setSaved] = useState(false);
  const dirty = text !== initial;
  const chars = arch?.memoryChars ?? bot.memory?.length ?? 0;
  return (
    <div data-xlb-bot-memory>
      <div className="flex items-center justify-between gap-2">
        <span className="text-[12px] font-medium text-ink-secondary">
          长期记忆 <span className="text-ink-tertiary">（MEMORY.md · 与人设成对, 执行层注入 ≤3000 字）</span>
        </span>
        {saved && <span className="text-[11px] text-success">已保存</span>}
      </div>
      {chars > 0 && <div className="mt-0.5 text-[11px] text-ink-tertiary">现有 {chars} 字</div>}
      <textarea
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          setSaved(false);
        }}
        rows={3}
        placeholder="可选：这个 bot 的长期记忆（跨会话带走的偏好/事实, 如「用户偏好简洁回答」）"
        className="mt-1.5 w-full resize-none rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 font-mono text-[12.5px] leading-[18px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
      />
      {dirty && (
        <button
          type="button"
          data-xlb-bot-memory-save
          onClick={() => {
            onMemorySave(text);
            setSaved(true);
          }}
          className="mt-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary transition-colors hover:bg-raised hover:text-ink"
        >
          保存记忆
        </button>
      )}
    </div>
  );
}

/** 2026-12-10 P1: 内置档案编辑面（soul / 权限倾向 / 模型 → api.patchBot("xlb")）。
 *  名字仍锁（后端 409）; arch 异步加载 → 调用侧 key 随 arch.updatedAt 复位草稿。
 *  执行层口径：permission「ask」名下新会话缺省严格模式（轻引擎+审批门）, 其余信任缺省。
 *  2026-12-11 P1+: 补 alwaysAllow 放行集编辑面（一行一条: 工具名或 run_shell 精确命令,
 *  无 startswith 前缀匹配）→ 随档案同 pill 保存（patchBot alwaysAllow）。 */
function BuiltinProfileEditor({
  bot,
  arch,
  api,
  onSaved,
}: {
  bot: XlbBotProfile;
  arch: XlbBot | null;
  api: BotPanelApi;
  onSaved: () => void;
}) {
  const [soul, setSoul] = useState((arch?.soul || "").trim());
  const [perm, setPerm] = useState(arch?.permission || "");
  const [model, setModel] = useState((arch?.model || "").trim());
  // 2026-12-11 P1+: alwaysAllow 放行集编辑面（严格会话审批门自动放行; 一行一条, 工具名或 run_shell 精确命令）
  const [allowRaw, setAllowRaw] = useState((arch?.alwaysAllow ?? []).join("\n"));
  const allow = allowRaw
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);
  const [saved, setSaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const dirty =
    soul !== (arch?.soul || "").trim() ||
    perm !== (arch?.permission || "") ||
    model !== (arch?.model || "").trim() ||
    allow.join("\n") !== (arch?.alwaysAllow ?? []).join("\n");
  return (
    <div data-xlb-bot-builtin-edit>
      <div className="flex items-center justify-between gap-2">
        <span className="text-[12px] font-medium text-ink-secondary">
          档案编辑 <span className="text-ink-tertiary">（soul/权限/模型/放行集 → 档案家 PATCH; 名字锁）</span>
        </span>
        {saved && <span className="text-[11px] text-success">已保存</span>}
      </div>
      <textarea
        value={soul}
        onChange={(e) => {
          setSoul(e.target.value);
          setSaved(false);
        }}
        rows={3}
        placeholder="内置小雷的人设（执行层注入回合, ≤2000 字）"
        className="mt-1.5 w-full resize-none rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 font-mono text-[12.5px] leading-[18px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
      />
      <div className="mt-1.5 flex items-center gap-2">
        <select
          value={perm}
          onChange={(e) => {
            setPerm(e.target.value);
            setSaved(false);
          }}
          className="rounded-lg border border-hairline/50 bg-inset/40 px-2 py-1 text-[12.5px] text-ink focus:border-focus focus:outline-none"
        >
          <option value="">权限 · 未设置</option>
          <option value="ask">ask（先问我 · 名下新会话缺省严格）</option>
          <option value="auto">auto（自动批准）</option>
          <option value="full">full（全开）</option>
          <option value="edits">edits（= auto 降级）</option>
        </select>
        <input
          value={model}
          onChange={(e) => {
            setModel(e.target.value);
            setSaved(false);
          }}
          placeholder="模型（缺省继承源）"
          className="w-full min-w-0 flex-1 rounded-lg border border-hairline/50 bg-inset/40 px-2 py-1 font-mono text-[12.5px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
        />
      </div>
      <div className="mt-1.5">
        <div className="flex items-center justify-between gap-2">
          <label
            className="text-[11px] font-medium text-ink-tertiary"
            data-xlb-bot-allowlist
            htmlFor="xlb-bot-allowlist"
          >
            alwaysAllow 放行集（严格会话自动放行 · 每行一条）
          </label>
          <span className="text-[10px] text-ink-tertiary">工具名 / run_shell 精确命令</span>
        </div>
        <textarea
          id="xlb-bot-allowlist"
          value={allowRaw}
          onChange={(e) => {
            setAllowRaw(e.target.value);
            setSaved(false);
          }}
          rows={2}
          placeholder={"如:\nrun_shell\ngit status --short"}
          className="mt-1 w-full resize-none rounded-lg border border-hairline/50 bg-inset/40 px-2.5 py-1.5 font-mono text-[12px] leading-[18px] text-ink placeholder:text-ink-tertiary focus:border-focus focus:outline-none"
        />
      </div>
      {dirty && (
        <button
          type="button"
          data-xlb-bot-builtin-save
          disabled={saving}
          onClick={() => {
            setSaving(true);
            api
              .patchBot(bot.id, { soul, permission: perm, model, alwaysAllow: allow })
              .then(() => {
                setSaved(true);
                onSaved();
              })
              .catch(() => {
                setSaved(false);
              })
              .finally(() => setSaving(false));
          }}
          className="mt-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary transition-colors hover:bg-raised hover:text-ink disabled:opacity-50"
        >
          {saving ? "保存中…" : "保存档案"}
        </button>
      )}
    </div>
  );
}

export function XlbBotPanel({
  api,
  active,
  busy,
  providers,
  open,
  onClose,
  onPatch,
  onOpenApps,
  onOpenToolsView,
  onOpenView,
  bot,
  ownedCount,
  onUpdateBot,
  onArchiveBot,
  onMemorySave,
}: {
  api: BotPanelApi;
  active: XlbSession | null;
  busy: boolean;
  providers: XlbProviderRow[];
  open: boolean;
  onClose: () => void;
  onPatch: BotPatch;
  /** 跳壳 Apps 玻璃面板（壳 XlbShell 侧关掉本面板再 setApps） */
  onOpenApps: (surface: "plugins" | "mcp") => void;
  /** 跳侧栏「工具」面板视图（壳 setView("tools")） */
  onOpenToolsView: () => void;
  /** 2026-10-28 loop 批 15: 跳壳全量画布视图（JS 编排 = setView("wf") / 编排 = setView("dag"), 壳先关本面板） */
  onOpenView: (v: "wf" | "dag") => void;
  /** 2026-10-29 loop 批 16: 面板跟「active 会话归属的 bot」走（壳 activeOwnerBot）——内置小雷 / user bot 两路 */
  bot: XlbBotProfile;
  /** 该 bot 名下会话数（壳 sessionsForBot 口径, 含已删 bot 回落桶） */
  ownedCount: number;
  /** user bot 档案编辑（壳 updateBot 写 localStorage）；内置小雷档案面只读, 壳不接 */
  onUpdateBot: (patch: BotArchivePatch) => void;
  /** 2026-11-25: user bot 两步确认归档（壳 archiveBot；档案移归档区可恢复, 其会话回落小雷桶但本体保留） */
  onArchiveBot: () => void;
  /** 2026-12-10 第 4 部分 P0: 存当前 bot 的长期记忆 MEMORY.md（壳 saveBotMemory 双写 壳 ls + /api/bots/{id}/memory） */
  onMemorySave: (content: string) => void;
}) {
  /** 批 15: 导航 tabs（OMB PanelShell L155-168 pill 行皮; 详情/扩展/JS 编排/设置） */
  const [tab, setTab] = useState<BotTab>("details");
  const [ext, setExt] = useState<ExtData | null>(null);
  const [wfRuns, setWfRuns] = useState<XlbWorkflowRuns | null>(null);
  const [orchRuns, setOrchRuns] = useState<XlbOrchestrate | null>(null);
  const [botCtx, setBotCtx] = useState<XlbBotContext | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // 2026-12-10 第 4 部分 P0: 档案家真数据（/api/bots/{bot.id}; 内置小雷 id="xlb"）
  const [botArch, setBotArch] = useState<XlbBot | null>(null);
  const [memText, setMemText] = useState("");

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [p, m, t, w, o, ctx] = await Promise.all([
        api.listPlugins(), api.listMcp(), api.listTools(),
        api.workflowRuns(10), api.orchestrate(10), api.botContext(),
      ]);
      // 2026-12-10: 只留计数不够（用户「看不到那些配置」）→ 行数据整体留档, 扩展 tab 内联渲染
      setExt({ plugins: p, mcp: m, tools: t });
      setWfRuns(w);
      setOrchRuns(o);
      setBotCtx(ctx);
    } catch (e) {
      setError(e instanceof Error ? e.message : "扩展清单加载失败");
    } finally {
      setLoading(false);
    }
  }, [api]);

  // 档案家真数据（独立拉, 失败不连坐扩展/wf 数据; 内置小雷 xlb + user bot 均走 /api/bots）
  const archBotId = bot.id;
  const loadArch = useCallback(async () => {
    try {
      const { bots } = await api.listBots();
      setBotArch(bots.find((b) => b.id === archBotId) ?? null);
    } catch {
      setBotArch(null); // 后端不可达 → 档案面回落壳侧数据（不假同步）
    }
  }, [api, archBotId]);

  // 长期记忆初值（后端 <id>.memory.md; 后端不可达 → 壳侧 bot.memory 兜底）
  const loadMem = useCallback(async () => {
    try {
      const m = await api.getBotMemory(archBotId);
      setMemText(m.content);
    } catch {
      setMemText(bot.memory ?? "");
    }
  }, [api, archBotId, bot.memory]);

  // 打开即拉数（面板是模态滑层, 每次打开都是新数据, 同 xlb-apps-panel 口径）
  useEffect(() => {
    if (open) {
      void refresh();
      void loadArch();
      void loadMem();
    }
  }, [open, refresh, loadArch, loadMem]);

  // Esc 关（dialog 惯例; 面板关时不挂监听, 同 xlb-apps-panel 写法）
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  /** 批 15: JS 编排 per-对话口径 —— 按当前会话过滤; 旧 wf 快照 session_id 缺失 → 未归属组如实列 */
  const sid = active?.id ?? null;
  const wfMine = wfRuns ? wfRuns.runs.filter((r) => r.session_id === sid) : [];
  const wfUnowned = wfRuns ? wfRuns.runs.filter((r) => !r.session_id) : [];
  const orchMine = orchRuns ? orchRuns.runs.filter((r) => r.session_id === sid) : [];
  const dataErr = error; // 拉数失败（含 wf/orchestrate）→ 各 tab 顶部统一告警
  const dataLoading = loading && wfRuns === null && ext === null;

  return (
    <aside
      data-xlb-bot-panel
      role="dialog"
      aria-label={`${bot.name} bot 信息`}
      className="animate-panel-in flex h-full w-[352px] max-w-full shrink-0 flex-col border-l border-hairline/40 bg-panel max-md:absolute max-md:inset-y-0 max-md:right-0 max-md:z-40"
    >
      <header className="flex items-center justify-end px-3 pt-3">
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭"
          title="关闭"
          className="flex size-8 items-center justify-center rounded-full bg-ink/[0.06] text-ink hover:bg-ink/[0.11]"
        >
          <X size={16} aria-hidden="true" />
        </button>
      </header>

      <div className="min-h-0 flex-1 overflow-y-auto px-4 pb-7">
        {/* hero（OMB PanelShell L55-63 皮: 居中列 + 76px 头像位）
            批 16: 头像跟 bot 档案走 —— 内置小雷 = XlbMaus 星舰（壳身份）, user bot = hue 渐变圆 */}
        <div className="flex flex-col items-center text-center">
          <XlbBotAvatar profile={bot} size={76} className="mt-1" />
          <div className="mt-2 text-[16px] font-semibold text-ink">{bot.name}</div>
          <div className="text-[12px] text-ink-tertiary">
            {bot.builtin ? `小雷版 Agent · 本地 Agent · ${xlbApiBase() || "同源"}` : `用户 bot · 壳侧档案 · ${xlbApiBase() || "同源"}`}
          </div>
        </div>

        {/* 2026-10-28 loop 批 15: 导航 tabs（OMB bot-panel/PanelShell.tsx L155-168 皮:
            role=tablist + pill 行 rounded-full px-[13px] py-1.5 text-[13.5px] + 选中 bg-ink/[0.07]） */}
        <div role="tablist" aria-label={`${bot.name} bot 面板`} data-xlb-bot-tabs className="mt-4 flex justify-center gap-1">
          {BOT_TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={tab === t.id}
              data-xlb-bot-tab={t.id}
              onClick={() => setTab(t.id)}
              className={
                "min-w-0 truncate rounded-full px-[13px] py-1.5 text-[13.5px] transition-colors " +
                (tab === t.id ? "bg-ink/[0.07] font-medium text-ink" : "text-ink-secondary hover:text-ink")
              }
              style={{ border: "none", cursor: "pointer" }}
            >
              {t.label}
            </button>
          ))}
        </div>
        <div role="tabpanel">
          {dataErr && <div role="alert" className="mt-3 rounded-lg bg-danger/10 px-2 py-1.5 text-[12px] text-danger">{dataErr}</div>}

          {tab === "details" && (
            <>
              <Section title="身份">
                <Row label="运行状态" value={busy ? "运行中…" : "就绪"} />
                <Row label="当前会话" value={active ? `…${active.id.slice(-6)}` : "未选择会话"} />
                <Row label="provider" value={providers.length > 0 ? `${providers.length} 个档案` : "未加载"} />
                {/* 批 16: 会话归属（壳 sessionsForBot 口径; 内置 = 未打标 + 已删 bot 回落桶） */}
                <Row label="归属对话" value={`${ownedCount} 条`} hint={bot.builtin ? "未打标会话 + 已删 bot 回落（缺省即小雷桶）" : "壳侧 mapping（xlb-session-bot-v1）"} />
                {!bot.builtin && bot.model && <Row label="模型绑定" value={bot.model} hint="该 bot 名下新会话 /patch 落库" />}
              </Section>
              {bot.builtin ? (
                <Section title="系统与记忆">
                  {!botCtx ? (
                    <>
                      <PendingRow name="系统提示词" />
                      <PendingRow name="技能" />
                      <PendingRow name="记忆" />
                    </>
                  ) : (
                    <>
                      <Row
                        label="系统提示词"
                        value={botCtx.system_prompt.available
                          ? `${botCtx.system_prompt.chars} 字 · ${botCtx.system_prompt.lines} 行`
                          : "未取到"}
                        hint={botCtx.system_prompt.path || botCtx.system_prompt.note}
                      />
                      <Row
                        label="技能"
                        value={botCtx.skills.total > 0
                          ? `${botCtx.skills.total} 个 · ${botCtx.skills.names.slice(0, 2).join("、")}${botCtx.skills.names.length > 2 ? "…" : ""}`
                          : "0 个"}
                        hint={botCtx.skills.names.join("、") || botCtx.skills.note}
                      />
                      <Row
                        label="记忆"
                        value={`${botCtx.memory.facts} facts · ${botCtx.memory.preferences} prefs`}
                        hint={botCtx.memory.note || "用户画像 facts/preferences 条数"}
                      />
                      {botCtx.memory.recent.length > 0 && (
                        <div className="mt-1 flex flex-col gap-0.5 px-2">
                          {botCtx.memory.recent.map((r, i) => (
                            <div key={i} className="truncate text-[11.5px] leading-[16px] text-ink-tertiary" title={r}>
                              · {r}
                            </div>
                          ))}
                        </div>
                      )}
                    </>
                  )}
                </Section>
              ) : (
                <Section title="档案（执行层不读 · B 记案）">
                  <Row label="系统提示词" value={bot.systemPrompt ? "已设置" : "未设置"} />
                  <Row label="权限倾向" value={XLB_BOT_PERMISSIONS.find((p) => p.value === (bot.permission ?? "ask-first"))?.label ?? "先问我"} />
                  <div className="px-2 text-[11.5px] leading-[16px] text-ink-tertiary">
                    档案存壳侧 localStorage; 设置 tab 可编辑。模型绑定例外 —— 新会话真 /patch。
                  </div>
                </Section>
              )}
            </>
          )}

          {tab === "library" && (
            <Section title="扩展（只读 · 真实数据）">
              {dataLoading ? (
                <div className="flex items-center gap-2 px-2 py-1.5 text-[13px] text-ink-secondary">
                  <Loader2 size={13} className="animate-spin" aria-hidden="true" /> 加载扩展…
                </div>
              ) : ext ? (
                <>
                  <ExtGroup title="插件" count={ext.plugins.plugins.length} note={ext.plugins.note} defaultOpen>
                    {ext.plugins.plugins.length === 0 && <div className="px-1.5 text-[12px] text-ink-tertiary">0 插件</div>}
                    {ext.plugins.plugins.map((pl) => (
                      <div key={pl.name} className="flex items-center gap-2 rounded px-1.5 py-1">
                        <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-ink" title={pl.description ?? pl.name}>
                          {pl.name}
                        </span>
                        <span className="shrink-0 text-[10.5px] text-ink-tertiary">{pl.channel}</span>
                        <span className="w-[104px] shrink-0 truncate text-right text-[10.5px] text-ink-tertiary" title={pl.facets.join(" · ") || "无注册面"}>
                          {pl.facets.length > 0 ? pl.facets.join(" · ") : "—"}
                        </span>
                      </div>
                    ))}
                  </ExtGroup>
                  <ExtGroup title="MCP 服务器" count={ext.mcp.servers.length} note={ext.mcp.note} defaultOpen>
                    {ext.mcp.servers.length === 0 && <div className="px-1.5 text-[12px] text-ink-tertiary">0 MCP 服务器（CLI /mcp 可连接）</div>}
                    {ext.mcp.servers.map((s, i) => (
                      <div key={`${s.name}-${i}`} className="rounded px-1.5 py-1">
                        <div className="flex items-center gap-2">
                          <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-ink">{s.name}</span>
                          {s.enabled === false && <span className="shrink-0 text-[10.5px] text-danger">停用</span>}
                          <span className="shrink-0 text-[10.5px] text-ink-tertiary">{s.transport}</span>
                          {typeof s.tool_count === "number" && s.tool_count > 0 && (
                            <span className="shrink-0 text-[10.5px] tabular-nums text-ink-tertiary">{s.tool_count} 工具</span>
                          )}
                        </div>
                        {(s.command || s.url) && (
                          <div className="mt-0.5 truncate font-mono text-[10.5px] text-ink-tertiary" title={s.command ?? s.url}>
                            {s.command ? s.command : s.url}
                          </div>
                        )}
                      </div>
                    ))}
                  </ExtGroup>
                  <ExtGroup title="工具" count={ext.tools.tools.length} note={ext.tools.note}>
                    {ext.tools.tools.length === 0 && <div className="px-1.5 text-[12px] text-ink-tertiary">0 工具</div>}
                    {ext.tools.tools.slice(0, 80).map((tl, i) => (
                      <div key={`${tl.name}-${i}`} className="flex items-center gap-2 rounded px-1.5 py-1">
                        <code className="min-w-0 flex-1 truncate text-[11.5px] text-ink" title={tl.description ?? tl.name}>
                          {tl.name}
                        </code>
                        {tl.server && (
                          <span className="max-w-[92px] shrink-0 truncate text-[10px] text-ink-tertiary" title={tl.server}>
                            {tl.server}
                          </span>
                        )}
                        {tl.shadowed && <span className="shrink-0 text-[10px] text-ink-tertiary" title="被内置同义工具抑制">被抑制</span>}
                        <span className="w-[40px] shrink-0 text-right text-[10px] text-ink-tertiary">
                          {tl.source === "builtin" ? "内置" : tl.source === "mcp" ? "MCP" : tl.source === "plugin" ? "插件" : tl.source}
                        </span>
                      </div>
                    ))}
                    {ext.tools.tools.length > 80 && (
                      <div className="px-1.5 text-[11px] text-ink-tertiary">
                        共 {ext.tools.tools.length} 个, 显示前 80 —— 完整清单走下方「工具」按钮
                      </div>
                    )}
                  </ExtGroup>
                </>
              ) : (
                !dataErr && <div className="px-2 py-1.5 text-[13px] text-ink-secondary">加载扩展中…</div>
              )}
              <div className="mt-1 flex flex-wrap gap-1.5 px-2">
                <button
                  type="button"
                  data-xlb-bot-goto="plugins"
                  onClick={() => onOpenApps("plugins")}
                  className="inline-flex items-center gap-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary hover:bg-raised hover:text-ink"
                >
                  <Puzzle size={13} aria-hidden="true" /> Apps 面板
                </button>
                <button
                  type="button"
                  data-xlb-bot-goto="mcp"
                  onClick={() => onOpenApps("mcp")}
                  className="inline-flex items-center gap-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary hover:bg-raised hover:text-ink"
                >
                  <Server size={13} aria-hidden="true" /> MCP
                </button>
                <button
                  type="button"
                  data-xlb-bot-goto="tools"
                  onClick={onOpenToolsView}
                  className="inline-flex items-center gap-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary hover:bg-raised hover:text-ink"
                >
                  <Wrench size={13} aria-hidden="true" /> 工具
                </button>
              </div>
            </Section>
          )}

          {tab === "wf" && (
            <>
              <Section title={active ? `JS 编排 · 本对话（…${active.id.slice(-6)}）` : "JS 编排 · 未选会话"}>
                {dataLoading ? (
                  <div className="flex items-center gap-2 px-2 py-1.5 text-[13px] text-ink-secondary">
                    <Loader2 size={13} className="animate-spin" aria-hidden="true" /> 加载编排记录…
                  </div>
                ) : (
                  <>
                    {wfMine.length === 0 && (
                      <div className="px-2 text-[11.5px] leading-[16px] text-ink-tertiary">
                        {active
                          ? "本对话还没有 JS 编排运行（跑一次 /orchestrate ad-hoc 模式后, 智能体自写 JS 的执行图会落在这里）"
                          : "未选择会话 —— JS 编排按对话归属; 先打开一个会话, 再看它是怎么编排的"}
                      </div>
                    )}
                    {wfMine.map((r, i) => <WfRunCard key={`wf-${r.ts}-${i}`} run={r} defaultOpen={i === 0} />)}
                    {wfUnowned.length > 0 && (
                      <div className="mt-1.5 opacity-60">
                        <div className="px-2 text-[11px] font-semibold text-ink-tertiary">未归属会话（旧快照 · 无 session_id）{` · ${wfUnowned.length}`}</div>
                        <div className="mt-1 flex flex-col gap-1">
                          {wfUnowned.map((r, i) => <WfRunCard key={`wfu-${r.ts}-${i}`} run={r} defaultOpen={false} />)}
                        </div>
                      </div>
                    )}
                  </>
                )}
              </Section>

              <Section title={active ? `编排账本 · 本对话` : "编排账本（全部会话）"}>
                {orchRuns && !dataLoading && orchMine.length === 0 && (
                  <div className="px-2 text-[11.5px] leading-[16px] text-ink-tertiary">
                    {active ? "本对话还没有 orchestrate 账本记录（跑一次 /orchestrate 后此处即有真实重建）" : "未选择会话 —— 先打开一个会话"}
                  </div>
                )}
                {orchRuns?.runs.filter((r) => active ? r.session_id === sid : true).map((r, i) => <OrchRunCard key={`orch-${r.ts}-${i}`} run={r} />)}
                {active && orchRuns && orchRuns.has_data === false && orchMine.length === 0 && (
                  <div className="px-2 text-[11.5px] text-ink-tertiary">{orchRuns.note ?? "账本里还没有 orchestrate 记录"}</div>
                )}
              </Section>

              <div className="mt-4 flex flex-wrap gap-1.5 px-2">
                <button
                  type="button"
                  data-xlb-bot-goto="wf"
                  onClick={() => onOpenView("wf")}
                  className="inline-flex items-center gap-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary hover:bg-raised hover:text-ink"
                >
                  <Workflow size={13} aria-hidden="true" /> 全量 JS 编排画布
                </button>
                <button
                  type="button"
                  data-xlb-bot-goto="dag"
                  onClick={() => onOpenView("dag")}
                  className="inline-flex items-center gap-1.5 rounded-full border border-hairline/40 bg-control/60 px-2.5 py-1 text-[12px] text-ink-secondary hover:bg-raised hover:text-ink"
                >
                  <GitBranch size={13} aria-hidden="true" /> 全量编排画布
                </button>
              </div>
            </>
          )}

          {tab === "settings" && (
            <>
              {bot.builtin ? (
                /* 2026-12-10 第 4 部分 P0: 内置小雷档案面接后端档案家真数据（/api/bots xlb;
                   旧「未设置（内置 · 只读）」stub 退役）—— 系统提示词/权限/模型 + 云电脑面 + MEMORY.md */
                <Section title="bot 档案（内置 · 档案家）">
                  <Row label="名字" value="小雷（锁）" />
                  <Row
                    label="系统提示词"
                    value={(botArch?.soul || bot.systemPrompt)?.trim() ? "已设置" : "未设置"}
                    hint={(botArch?.soul || bot.systemPrompt || "").trim() || undefined}
                  />
                  <Row
                    label="权限倾向"
                    value={botArch?.permission ? botArch.permission : "未设置"}
                    hint="执行层映射（ask → 名下新会话缺省严格模式）"
                  />
                  <Row label="模型绑定" value={botArch?.model || bot.model || "未设置"} />
                  <Row
                    label="执行环境（云电脑）"
                    value={
                      botArch
                        ? [botArch.computer === "local" ? "本机" : "云电脑", botArch.cloudBackend, botArch.machine]
                            .filter(Boolean)
                            .join(" · ")
                        : computerLabel(bot)
                    }
                  />
                  <div className="px-2">
                    {/* 2026-12-10 P1: 内置档案编辑面（soul/权限/模型 → 档案家 PATCH; key 随 arch 刷新复位草稿） */}
                    <BuiltinProfileEditor
                      key={`${bot.id}:${botArch?.updatedAt ?? ""}`}
                      bot={bot}
                      arch={botArch}
                      api={api}
                      onSaved={() => void loadArch()}
                    />
                  </div>
                  <div className="px-2">
                    <BotMemoryEditor bot={bot} arch={botArch} initial={memText} onMemorySave={onMemorySave} />
                  </div>
                  <div className="px-2 text-[11.5px] leading-[16px] text-ink-tertiary">
                    档案存后端档案家（~/.xiaolei/bots/xlb.json + xlb.memory.md; 执行层按档案装配注入回合）。
                    内置名字锁; 长期记忆可改; soul/权限/模型在上方档案编辑面改（ask 名下新会话缺省严格模式）。
                  </div>
                </Section>
              ) : (
                /* 2026-12-10 第 4 部分 P0: user bot 档案可编辑（壳 ls + /api/bots 双写; 旧纯壳侧方案 A 退役） */
                <Section title="bot 档案（可编辑 · 档案家）">
                  <BotProfileEditor key={bot.id} bot={bot} onSave={onUpdateBot} />
                  <div className="px-2">
                    <Row
                      label="执行环境（云电脑）"
                      value={
                        botArch
                          ? [botArch.computer === "local" ? "本机" : "云电脑", botArch.cloudBackend, botArch.machine]
                              .filter(Boolean)
                              .join(" · ")
                          : computerLabel(bot)
                      }
                      hint={bot.synced ? "档案已同步后端" : "档案未同步（后端不可达, 仅壳侧）"}
                    />
                    <div className="mt-1.5">
                      <BotMemoryEditor bot={bot} arch={botArch} initial={memText} onMemorySave={onMemorySave} />
                    </div>
                  </div>
                </Section>
              )}
              <Section title="模型">
                <div className="flex items-center justify-between gap-3 rounded-lg px-2 py-1.5">
                  <span className="shrink-0 text-[13px] text-ink-secondary">会话级覆盖</span>
                  <XlbModelChip
                    model={active?.model ?? ""}
                    providers={providers}
                    busy={busy}
                    hasSession={!!active}
                    onCommit={(m) => onPatch({ model: m })}
                  />
                </div>
                <div className="px-2 text-[11.5px] leading-[16px] text-ink-tertiary">
                  写入当前会话 /patch model（未选会话时只能看目录, 不能提交）
                </div>
              </Section>
              <Section title="权限">
                <div className="flex items-center justify-between gap-3 rounded-lg px-2 py-1.5">
                  <span className="text-[13px] text-ink-secondary">自动批准工具调用</span>
                  <input
                    type="checkbox"
                    aria-label="自动批准工具调用"
                    disabled={!active}
                    checked={active?.auto_approve ?? false}
                    onChange={(e) => onPatch({ auto_approve: e.target.checked })}
                    style={{ accentColor: "var(--color-accent)", margin: 0 }}
                  />
                </div>
                <div className="px-2 text-[11.5px] leading-[16px] text-ink-tertiary">
                  {active ? "写入当前会话 /patch auto_approve（关闭时工具调用逐次问你）" : "未选择会话, 无权限可写"}
                </div>
              </Section>
              {!bot.builtin && (
                /* 批 16 user bot 删除面 → 2026-11-25 改归档（两步确认; 名下会话回落小雷桶但本体保留, 壳 archiveBot 处理） */
                <Section title="归档机器人">
                  <BotDeleteSection bot={bot} onConfirm={onArchiveBot} />
                </Section>
              )}
            </>
          )}
        </div>
      </div>
    </aside>
  );
}
