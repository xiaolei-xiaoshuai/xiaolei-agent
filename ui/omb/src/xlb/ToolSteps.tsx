// ui/omb/src/xlb/ToolSteps.tsx
// 任务#2 运行步骤条：让用户看到模型每一步在干什么（对齐 OMB ToolActivity 词汇,
// 视觉走壳内联风格 + 皮肤 CSS 变量）。两种来源：
//   ① live  —— 轻引擎 SSE type:"tool" 事件（tool_call 无输出=进行中, tool_result 带 output_digest=完成）
//   ② ledger —— 信任模式 run_unified 零事件流 → done 后 GET /sessions/{sid}/tool-steps 账本回放兜底
// 2026-10-27 loop 批 9: 卡片位/宽对齐 OMB VerifyCard（w-[22rem] 右端浮动于 composer 上方,
// 不再消息列内联左对齐; 父容器右对齐由 XlbShell data-xlb-run-card wrapper 承担）。

import { useEffect, useState } from "react";
import { CheckCircle2, ChevronDown, ChevronUp, Loader2, ListChecks, X, XCircle } from "lucide-react";
import type { XlbToolStep } from "./xlb-api";

/** 工具名 → 人话标签（OMB tool-step-label.ts 的语义, 换成小雷内置工具表）。 */
const STEP_LABELS: Record<string, string> = {
  read_file: "读取文件",
  read_multiple_files: "批量读文件",
  write_file: "写入文件",
  edit_file: "编辑文件",
  delete_file: "删除文件",
  search_files: "搜索文件",
  list_directory: "浏览目录",
  directory_tree: "目录树",
  execute_shell: "运行命令",
  execute_python: "运行 Python",
  fetch_url: "抓取网页",
  task: "派遣子代理",
  orchestrate: "多代理编排",
  update_goal: "更新目标",
  write_todos: "更新计划",
  followup_task: "追加指令",
  list_agents: "查看子代理",
  wait_agent: "等待子代理",
  interrupt_agent: "打断子代理",
  think: "思考",
};

/** 剥 mcp 前缀（mcp__github__issue_create → issue_create）取短名。 */
export function toolStepLabel(tool: string): string {
  let bare = tool;
  if (bare.startsWith("mcp__")) bare = bare.slice(5).split("__").pop() ?? bare;
  const hit = STEP_LABELS[bare];
  if (hit) return hit;
  const m = /^[a-z_]+(?=[0-9]|$)/.exec(bare);
  return m ? `调用 ${bare}` : tool || "未知工具";
}

/** 一次工具事件 → 一步（或对该步的更新）。返回 null = 非工具事件, 忽略。
 *  兼容两种线形:
 *   - 轻引擎: {type:"tool", id?, name, args_digest?, output_digest?}（output_digest 在=完成）
 *   - 协议形: {type:"tool", tool, args_digest, ok}（XlbSseEventFuture.tool 原样）
 *  key = 事件 id（轻引擎同一次调用 call/result 两个事件同 id → upsert 而非追加）。
 */
export interface ToolStepUpdate {
  step: XlbToolStep;
  key?: string;
}

export function normalizeToolStep(ev: unknown): ToolStepUpdate | null {
  if (!ev || typeof ev !== "object") return null;
  const e = ev as Record<string, unknown>;
  if (e.type !== "tool") return null;
  const id = typeof e.id === "string" ? e.id : undefined;
  if (typeof e.name === "string") {
    // 轻引擎形: name + (args_digest | output_digest)；tool_result 事件带 output_digest=完成
    const startedTs = typeof e.started_ts === "number" ? e.started_ts : undefined;
    const durationMs = typeof e.duration_ms === "number" ? e.duration_ms : undefined;
    return {
      key: id,
      step: {
        tool: e.name,
        ok: e.output_digest !== undefined ? true : undefined,
        args_digest: typeof e.args_digest === "string" ? e.args_digest : undefined,
        output_digest: typeof e.output_digest === "string" ? e.output_digest : undefined,
        // 2026-10-26 耗时增强: 轻引擎 SSE 帧 started_ts(call/result 同基准)/duration_ms(完成帧)
        ...(startedTs !== undefined ? { started_ts: startedTs } : {}),
        ...(durationMs !== undefined ? { duration_ms: durationMs } : {}),
      },
    };
  }
  if (typeof e.tool === "string") {
    // 协议形（XlbSseEventFuture.tool）: 每个事件 = 一步（call 完成态, ok 在事件里）
    const startedTs = typeof e.started_ts === "number" ? e.started_ts : undefined;
    const durationMs = typeof e.duration_ms === "number" ? e.duration_ms : undefined;
    return {
      key: id,
      step: {
        tool: e.tool,
        ok: typeof e.ok === "boolean" ? e.ok : undefined,
        args_digest: typeof e.args_digest === "string" ? e.args_digest : undefined,
        ...(startedTs !== undefined ? { started_ts: startedTs } : {}),
        ...(durationMs !== undefined ? { duration_ms: durationMs } : {}),
      },
    };
  }
  return null;
}

/** 耗时人话化（2026-10-26）: <1s→ms、<60s→一位小数秒、否则 m s；缺失返回 undefined。 */
export function fmtMs(ms?: number): string | undefined {
  if (ms === undefined || ms === null || Number.isNaN(ms) || ms < 0) return undefined;
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) {
    const s = ms / 1000;
    return `${s < 10 ? s.toFixed(1) : Math.round(s)}s`;
  }
  const m = Math.floor(ms / 60_000);
  const s = Math.round((ms % 60_000) / 1000);
  return `${m}m ${s}s`;
}

/** upsert: 同 key 的"完成"事件更新原步骤（不追加第二条）; 无 key 直接追加。 */
export function upsertToolSteps(cur: XlbToolStep[], u: ToolStepUpdate): XlbToolStep[] {
  if (u.key !== undefined) {
    const i = cur.findIndex((s) => (s as XlbToolStep & { _key?: string })._key === u.key);
    if (i >= 0) {
      const next = cur.slice();
      // 只合并非 undefined 字段: tool_result 事件没带的 args_digest 不许擦掉 call 事件已写入的
      const patch = Object.fromEntries(Object.entries(u.step).filter(([, v]) => v !== undefined));
      next[i] = { ...next[i], ...(patch as Partial<XlbToolStep>) };
      return next;
    }
  }
  const withKey = u.key !== undefined ? ({ ...u.step, _key: u.key } as XlbToolStep) : u.step;
  // 封顶: 超长回合只留最近 200 条（渲染性能）
  return [...cur, withKey].slice(-200);
}

export type ToolStepSource = "live" | "ledger";

/** 运行步骤条（消息区, live 气泡前）。steps 空 → 渲染 null。
 * 2026-10-27 loop 批 2: 视觉皮对齐 OMB 玻璃卡（VerifyCard L41-44: rounded-2xl +
 *   border-hairline/40 + bg-raised/95 + shadow-lg + backdrop-blur-sm）+ OMB 状态图标
 *   （CheckCircle2/XCircle, 在飞点仍走 OMB animate-status-pulse）+ 步详情 pre 块（OMB L41/45
 *   rounded-lg bg-inset p-2.5 font-mono text-xs）。文案 / data-testid / animate-status-pulse
 *   / step-open 全部保留 —— 数据层是壳自有, 皮抄 OMB。超过 6 步默认收起（OMB VerifyCard L36）。
 * 2026-10-27 loop 批 3: 头右槽 OMB run box 化 —— chevron + X 常显（VerifyCard L58-65 双
 *   ICON_BUTTON, 非 >6 才出）; collapsed 初值 = steps.length > 6（OMB defaultCollapsed L36,
 *   旧 xlb 是展开初值 + many 才显钮）; X = 组件级 dismissed（本会话周期不再显, steps 清空
 *   即卸载重算）。ICON_BUTTON 皮串含 focus-visible ring（OMB L20-21 原串）。 */
export function ToolSteps({ steps, source }: { steps: XlbToolStep[]; source: ToolStepSource }) {
  const [open, setOpen] = useState<Set<number>>(() => new Set());
  // OMB VerifyCard L36: defaultCollapsed = steps.length > 6
  const [collapsed, setCollapsed] = useState(steps.length > 6);
  // 批 3: X 关闭钮 → 本周期摘卡（steps 归零卸载后初值重算）
  const [dismissed, setDismissed] = useState(false);
  if (steps.length === 0 || dismissed) return null;
  const okN = steps.filter((s) => s.ok === true).length;
  const badN = steps.filter((s) => s.ok === false).length;
  const runN = steps.length - okN - badN;
  const toggle = (i: number) =>
    setOpen((cur) => {
      const next = new Set(cur);
      if (next.has(i)) next.delete(i);
      else next.add(i);
      return next;
    });
  return (
    <section
      data-testid="tool-steps"
      aria-label={source === "live" ? "运行步骤" : "运行步骤（账本回放）"}
      className="w-[22rem] max-w-full overflow-hidden rounded-2xl border border-hairline/40 bg-raised/95 shadow-lg backdrop-blur-sm"
    >
      <div className="flex items-center gap-2 px-3 py-2">
        <ListChecks size={14} className="shrink-0 text-accent" aria-hidden="true" />
        <div className="flex min-w-0 flex-1 flex-col">
          <span className="text-[13px] font-medium leading-5 text-ink">
            {source === "live" ? "运行步骤" : "运行步骤（账本回放）"}
          </span>
          <span role="status" aria-live="polite" aria-atomic="true" className="text-[12px] leading-4 text-ink-secondary">
            {steps.length} 次工具调用{runN > 0 ? ` · ${runN} 进行中` : ""}{badN > 0 ? ` · ${badN} 失败` : ""}
          </span>
        </div>
        {/* 批 3: OMB run box 头右槽 = chevron + X 常显双 ICON_BUTTON（VerifyCard L58-65） */}
        <button
          type="button"
          onClick={() => setCollapsed((c) => !c)}
          aria-expanded={!collapsed}
          aria-label={collapsed ? "展开步骤" : "收起步骤"}
          title={collapsed ? "展开步骤" : "收起步骤"}
          className="flex size-7 shrink-0 items-center justify-center rounded-lg text-ink-secondary outline-none hover:bg-raised-hover hover:text-ink focus-visible:ring-2 focus-visible:ring-accent/60"
        >
          {collapsed ? <ChevronUp size={14} aria-hidden="true" /> : <ChevronDown size={14} aria-hidden="true" />}
        </button>
        <button
          type="button"
          onClick={() => setDismissed(true)}
          aria-label="关闭运行步骤"
          title="关闭运行步骤"
          className="flex size-7 shrink-0 items-center justify-center rounded-lg text-ink-secondary outline-none hover:bg-raised-hover hover:text-ink focus-visible:ring-2 focus-visible:ring-accent/60"
        >
          <X size={14} aria-hidden="true" />
        </button>
      </div>
      {!collapsed && (
        <ol
          aria-label="步骤列表"
          className="max-h-56 overflow-y-auto border-t border-hairline/25 px-2 py-1"
        >
          {steps.map((s, i) => (
            <StepRow key={i} step={s} open={open.has(i)} onToggle={() => toggle(i)} />
          ))}
        </ol>
      )}
    </section>
  );
}

/** 单步行（OMB VerifyCard L75-85 皮: 状态图标 + 人话标签 + mono 工具名 + 耗时槽; 详情 pre 块 OMB L41/45）。
 *  保留 data-testid=step-duration / live-elapsed / step-open / animate-status-pulse。 */
function StepRow({ step, open, onToggle }: { step: XlbToolStep; open: boolean; onToggle: () => void }) {
  const running = step.ok === undefined;
  const failed = step.ok === false;
  const hasDetail = !!(step.args_digest || step.output_digest);
  return (
    <li className="min-w-0">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        className={
          "flex min-w-0 items-center gap-2 rounded-lg px-2 py-1 text-left hover:bg-raised-hover " +
          (hasDetail ? "cursor-pointer" : "cursor-default")
        }
      >
        {running ? (
          /* 2026-10-27 loop 批 2: 在飞指示 = OMB VerifyCard L12 running 皮（Loader2 animate-spin text-accent）
             —— 旧 animate-status-pulse 圆点已撤（批 2 对齐 OMB spinner 形态） */
          <Loader2 size={14} aria-hidden="true" className="size-4 shrink-0 animate-spin text-accent" />
        ) : failed ? (
          <XCircle size={14} aria-hidden="true" className="size-4 shrink-0 text-danger" />
        ) : (
          <CheckCircle2 size={14} aria-hidden="true" className="size-4 shrink-0 text-success" />
        )}
        <span className="shrink-0 text-[13px] font-medium leading-5 text-ink">{toolStepLabel(step.tool)}</span>
        <code className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-ink-secondary" title={step.tool}>
          {step.tool}
        </code>
        {/* 2026-10-26 耗时槽: 在飞步走 started_ts 本地秒表（LiveElapsed）, 无 started_ts
            （旧数据）退回静态 "…"; 完成步走 duration_ms（fmtMs）, 缺失显 "—" */}
        {running ? (
          step.started_ts !== undefined ? (
            <LiveElapsed since={step.started_ts} />
          ) : (
            <span aria-hidden="true" className="text-[11px] text-ink-tertiary opacity-55">…</span>
          )
        ) : (
          <span data-testid="step-duration" className="shrink-0 text-[11px] text-ink-tertiary tabular-nums">
            {fmtMs(step.duration_ms) ?? "—"}
          </span>
        )}
      </button>
      {open && hasDetail && (
        /* 展开详情套 OMB .step-open 手风琴（styles.css L1394: grid-rows 0fr→1fr +
            > * min-height 0 单孩子包裹结构; L1498/L1509 reduced-motion 双守卫兜底） */
        <div className="step-open">
          <div className="flex flex-col gap-1.5 px-2 pb-1.5 pt-0.5">
            {step.args_digest && (
              <>
                <div className="text-[11px] font-medium text-ink-secondary">输入</div>
                <pre dir="ltr" className="max-h-52 overflow-auto rounded-lg bg-inset p-2.5 font-mono text-xs whitespace-pre-wrap break-words text-ink">
                  {step.args_digest}
                </pre>
              </>
            )}
            {step.output_digest && (
              <>
                <div className="text-[11px] font-medium text-ink-secondary">输出</div>
                <pre dir="ltr" className="max-h-64 overflow-auto rounded-lg bg-inset p-2.5 font-mono text-xs whitespace-pre-wrap break-words text-ink">
                  {step.output_digest}
                </pre>
              </>
            )}
          </div>
        </div>
      )}
    </li>
  );
}

/** 在飞步秒表（2026-10-26）: started_ts（epoch 秒 float）→ 本地 1s tick 的 fmtMs 读数。
 *  纯展示, 无网络；步完成（父组件重渲染成完成态）后本组件即被卸载。 */
export function LiveElapsed({ since }: { since: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  const ms = Math.max(0, now - since * 1000);
  return (
    <span
      data-testid="live-elapsed"
      aria-label={`已用时 ${fmtMs(ms) ?? "0ms"}`}
      style={{ color: "var(--color-ink-tertiary)", fontVariantNumeric: "tabular-nums" }}
    >
      {fmtMs(ms) ?? "0ms"}
    </span>
  );
}
