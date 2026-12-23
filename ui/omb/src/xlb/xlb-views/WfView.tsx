/**
 * WfView — cc-haha 风格 JS 编排只读画布（2026-10-25）。
 * 数据 = GET /api/extensions/workflow-runs（js_workflow.persist_workflow_run 快照）：
 * 智能体自己写的那段 JS（$dag/agent()/parallel()）跑出来的**真实执行图**
 * agent_graph（nodes = agent() 调用轨迹, edges = 依赖边）+ JS 源码。
 *
 * **纯查看**（用户拍板 2026-10-25："不改增添的功能，也不改修改的功能，只做一个看的"）：
 * 无加节点/改节点/重放入口——图是 agent 的 JS 写的，画布只回答
 * "哪些完成了、哪些没完成、状态怎么样"。
 * 上部 = 团队层级图（leader = fan-in 收敛节点「收尾归并」, 虚线连并行成员）;
 * 下部 = 按依赖分层任务卡（#N label: prompt + 状态徽标 + engine + 起点/依赖 + 进度条）
 * + JS 源码折叠查看（只读 <pre>）。
 */
import { useState, type CSSProperties } from "react";
import { Workflow, Braces, Bot } from "lucide-react";
import type { XlbWorkflowRun, XlbWfNode, XlbWorkflowRuns } from "../xlb-api";
import { CARD, Badge, EmptyState, SectionTitle } from "./ViewKit";

type WfEdge = { from: string; to: string };

/** 状态归一（纯函数, 守卫可直测）：Node 桥 status 词表宽松映射, 未知 → unknown。 */
export function wfStatusMeta(status?: string): {
  cls: "done" | "failed" | "skipped" | "running" | "unknown";
  label: string;
  barPct: number;
  barColor: string;
} {
  const s = (status ?? "").toLowerCase();
  if (["done", "completed", "success", "ok", "passed"].includes(s))
    return { cls: "done", label: "完成", barPct: 100, barColor: "var(--color-success)" };
  if (["error", "failed", "failure", "timeout", "cancelled"].includes(s))
    return { cls: "failed", label: "失败", barPct: 100, barColor: "var(--color-danger)" };
  if (["skipped", "skipped_upstream"].includes(s))
    return { cls: "skipped", label: "跳过", barPct: 0, barColor: "var(--color-ink-tertiary)" };
  if (["running", "started", "in_progress"].includes(s))
    return { cls: "running", label: "运行中", barPct: 60, barColor: "var(--color-accent)" };
  return { cls: "unknown", label: status ? status : "未知", barPct: 0, barColor: "var(--color-ink-tertiary)" };
}

/** 状态计数（纯函数）：done/failed/skipped/running/total（unknown 归入 total）。 */
export function wfStatusCounts(nodes: XlbWfNode[]): {
  done: number; failed: number; skipped: number; running: number; total: number;
} {
  const c = { done: 0, failed: 0, skipped: 0, running: 0, total: nodes.length };
  for (const n of nodes) {
    const cls = wfStatusMeta(n.status).cls;
    if (cls === "done") c.done += 1;
    else if (cls === "failed") c.failed += 1;
    else if (cls === "skipped") c.skipped += 1;
    else if (cls === "running") c.running += 1;
  }
  return c;
}

/** Leader = 入边（被依赖）最多的节点（fan-in 收敛点, 即「收尾归并」）。无边/全并行 → null。 */
export function pickLeader(nodes: XlbWfNode[], edges: WfEdge[]): string | null {
  const inDeg = new Map<string, number>();
  for (const e of edges) inDeg.set(e.to, (inDeg.get(e.to) ?? 0) + 1);
  let best: string | null = null;
  let bestD = 0;
  for (const n of nodes) {
    const d = inDeg.get(n.label) ?? 0;
    if (d > bestD) { best = n.label; bestD = d; }
  }
  return best;
}

/** 依赖分层（纯函数, 同 DagView buildRunGraph 规则）: level = 0 或 1+max(dep level), 环截断。
 *  返回 layers[i] = 该层节点（agent() 调用序保序）; 未知依赖/悬空边静默忽略。 */
export function wfLevels(nodes: XlbWfNode[], edges: WfEdge[]): XlbWfNode[][] {
  const idSet = new Set(nodes.map((n) => n.label));
  const depOf = new Map<string, string[]>();
  for (const e of edges) {
    if (!idSet.has(e.from) || !idSet.has(e.to)) continue;
    depOf.set(e.to, [...(depOf.get(e.to) ?? []), e.from]);
  }
  const cache = new Map<string, number>();
  const levelOf = (id: string, guard = new Set<string>()): number => {
    const hit = cache.get(id);
    if (hit !== undefined) return hit;
    if (guard.has(id)) return 0; // 环 → 截断
    guard.add(id);
    const deps = (depOf.get(id) ?? []).filter((d) => idSet.has(d));
    const lv = deps.length ? 1 + Math.max(...deps.map((d) => levelOf(d, guard))) : 0;
    cache.set(id, lv);
    return lv;
  };
  const out: XlbWfNode[][] = [];
  nodes.forEach((n) => {
    const lv = levelOf(n.label);
    (out[lv] ??= []).push(n);
  });
  return out;
}

/** 成员 = 除 leader 外全部节点（agent() 调用序保序）; 无 leader → 全员。 */
export function wfMembers(nodes: XlbWfNode[], leader: string | null): XlbWfNode[] {
  return nodes.filter((n) => n.label !== leader);
}

function fmtElapsed(run: XlbWorkflowRun): string {
  return run.elapsed != null ? `${run.elapsed}s` : "—";
}

/** 进度条（纯查看: 颜色/填充按状态终态语义, 无动画无交互） */
function WfBar({ status, width = "100%" }: { status?: string; width?: string }) {
  const m = wfStatusMeta(status);
  return (
    <div style={{ height: 4, borderRadius: 999, background: "var(--color-inset)", overflow: "hidden", width }}>
      <div style={{ height: "100%", width: `${m.barPct}%`, borderRadius: 999, background: m.barColor }} />
    </div>
  );
}

/** B1 2026-10-30: bot 过滤 chip 样式（选中态与运行切换 pill 同款 accent 口径） */
function botChipStyle(active: boolean): CSSProperties {
  return {
    display: "inline-flex", alignItems: "center", gap: 4,
    fontSize: 11, cursor: "pointer", borderRadius: 999, padding: "3px 10px",
    background: active ? "var(--color-inset)" : "transparent",
    color: active ? "var(--color-ink)" : "var(--color-ink-tertiary)",
    border: `1px solid ${active ? "var(--color-hairline)" : "transparent"}`,
    fontWeight: active ? 600 : 400,
  };
}

/** 节点卡里的 pill（label + engine 模型名） */
function NodePill({ n }: { n: XlbWfNode }) {
  return (
    <span style={{ display: "inline-flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
      <code style={{ fontFamily: "ui-monospace, monospace", fontSize: 12, fontWeight: 600, color: "var(--color-ink)" }}>{n.label}</code>
      {n.model && (
        <span style={{ fontSize: 10, padding: "1px 7px", borderRadius: 999, background: "var(--color-inset)", border: "1px solid var(--color-hairline)", color: "var(--color-ink-tertiary)" }}>
          {n.model.split("/").pop()}
        </span>
      )}
    </span>
  );
}

/** 团队层级图（固定 640 宽世界盒: leader 顶部居中, 成员单行均分 ≤8 槽, 虚线连; 超员 +N） */
const TEAM_W = 640;
const TEAM_H = 220;
const LEADER_Y = 12;
const MEMBER_Y = 128;
const LEADER_W = 220;
const SLOT_N = 8;

export function WfView({ data, loading, note }: {
  data: XlbWorkflowRuns | null;
  loading: boolean;
  note?: string;
}) {
  const [selRun, setSelRun] = useState(0);
  const [showScript, setShowScript] = useState(false);
  // B1 2026-10-30: 画布按 bot 分桶 —— 过滤 chips 从返回 runs 的 bot 字段去重得出
  // （只读画布不拉 user bot 列表；某 bot 无快照则不出 chip，口径诚实）
  const [botFilter, setBotFilter] = useState<string>("all");

  if (loading && !data) {
    return <div style={CARD}><SectionTitle icon={<Workflow size={16} />} title="JS 编排" meta="加载中…" /></div>;
  }
  if (!data || !data.has_data) {
    return (
      <div style={CARD}>
        <SectionTitle icon={<Workflow size={16} />} title="JS 编排" meta="agent 写的 JS 编排 · 只读画布" />
        <EmptyState text="还没有 JS 编排运行" sub={data?.note ?? note ?? "跑一次 /orchestrate（ad-hoc 模式, 智能体自己写 JS 的 $dag 编排）后此处即有真实执行图"} />
      </div>
    );
  }
  // 去重 bot（保首次出现序）；"all" 视为默认不过滤
  const botChips: string[] = [];
  for (const r of data.runs) {
    const b = r.bot ?? "小雷";
    if (!botChips.includes(b)) botChips.push(b);
  }
  const effectiveBot = botChips.includes(botFilter) ? botFilter : "all";
  const shownRuns = effectiveBot === "all" ? data.runs : data.runs.filter((r) => (r.bot ?? "小雷") === effectiveBot);
  // selRun 越界/被过滤后 → 收敛到可见范围（切 bot 或数据变短都不崩）
  const selIdx = shownRuns.length ? Math.min(selRun, shownRuns.length - 1) : 0;
  const run: XlbWorkflowRun = shownRuns[selIdx]!;
  const nodes = run.agent_graph?.nodes ?? [];
  const edges = run.agent_graph?.edges ?? [];
  const leader = pickLeader(nodes, edges);
  const members = wfMembers(nodes, leader);
  const levels = wfLevels(nodes, edges);
  const counts = wfStatusCounts(nodes);
  const leaderNode = leader ? nodes.find((n) => n.label === leader) : undefined;
  const shown = members.slice(0, SLOT_N);
  const overflow = members.length - shown.length;
  const slotW = TEAM_W / SLOT_N;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <SectionTitle
        icon={<Workflow size={16} />}
        title="JS 编排"
        meta={`agent 自写 JS 的真实执行图 · 只读 · 最近 ${shownRuns.length} 次`}
      />
      {/* B1 2026-10-30: bot 工作区过滤 chips（快照按 bot 分桶, 每个机器人只看自己那堆） */}
      {botChips.length > 1 && (
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          <button
            type="button"
            onClick={() => { setBotFilter("all"); setSelRun(0); }}
            style={botChipStyle(effectiveBot === "all")}
          >
            全部
          </button>
          {botChips.map((b) => (
            <button
              key={b}
              type="button"
              onClick={() => { setBotFilter(b); setSelRun(0); }}
              style={botChipStyle(effectiveBot === b)}
            >
              <Bot size={11} aria-hidden /> {b}
            </button>
          ))}
        </div>
      )}
      {/* 运行切换 pills */}
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
        {shownRuns.length === 0 ? (
          <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>该 bot 还没有 JS 编排运行</div>
        ) : shownRuns.map((r, i) => (
          <button
            key={`${r.ts}-${i}`}
            type="button"
            onClick={() => { setSelRun(i); setShowScript(false); }}
            style={{
              fontSize: 12, cursor: "pointer", borderRadius: 999, padding: "4px 12px",
              background: i === selIdx ? "var(--color-accent)" : "var(--color-inset)",
              color: i === selIdx ? "var(--color-accent-ink)" : "var(--color-ink-secondary)",
              border: `1px solid ${i === selIdx ? "var(--color-accent)" : "var(--color-hairline)"}`,
              fontWeight: i === selIdx ? 600 : 400,
            }}
          >
            {r.label || `run#${i + 1}`} {r.success ? "✓" : "✗"}{r.agent_count ?? nodes.length} agents
            {/* bot 徽标：非小雷桶才显，一眼区分两个机器人的编排 */}
            {(r.bot ?? "小雷") !== "小雷" && (
              <span style={{
                marginLeft: 6, fontSize: 10, padding: "1px 6px", borderRadius: 999,
                background: "var(--color-inset)", border: "1px solid var(--color-hairline)",
                color: "var(--color-ink-secondary)",
              }}>
                {r.bot}
              </span>
            )}
          </button>
        ))}
      </div>

      {/* 统计行（cc-haha 顶部口径） */}
      {shownRuns.length > 0 && (
      <div style={{ ...CARD, padding: "10px 14px" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", fontSize: 12 }}>
          <span style={{ fontWeight: 600, color: "var(--color-ink)" }}>{run.label || "（未命名编排）"}</span>
          <Badge tone={run.success ? "ok" : "warn"}>{run.success ? "成功" : "失败"}</Badge>
          {/* B1: 归属 bot 工作区徽标（小雷桶缺省不显，非小雷一眼可辨） */}
          {(run.bot ?? "小雷") !== "小雷" && (
            <span style={{ display: "inline-flex", alignItems: "center", gap: 4, fontSize: 11, color: "var(--color-ink-secondary)" }}>
              <Bot size={11} aria-hidden /> {run.bot}
            </span>
          )}
          <span style={{ color: "var(--color-ink-secondary)" }}>{counts.done}/{counts.total} 完成</span>
          {counts.skipped > 0 && <span style={{ color: "var(--color-ink-tertiary)" }}>{counts.skipped} 跳过</span>}
          {counts.failed > 0 && <span style={{ color: "var(--color-danger)" }}>{counts.failed} 失败</span>}
          <span style={{ color: "var(--color-ink-tertiary)" }}>{fmtElapsed(run)}</span>
          {run.error && <span style={{ color: "var(--color-danger)", fontFamily: "ui-monospace, monospace" }}>{run.error}</span>}
        </div>
      </div>
      )}

      {shownRuns.length > 0 && (
      <>
      {/* 团队层级图：leader（fan-in 收敛）居上, 并行成员在下, 虚线连接 */}
      <div style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)", marginBottom: 10 }}>
          团队层级{leader ? "（收尾节点 · 虚线连并行成员）" : "（全并行 · 无收敛节点）"}
        </div>
        <div style={{ overflowX: "auto" }}>
          <div style={{ position: "relative", width: TEAM_W, height: TEAM_H, margin: "0 auto" }}>
            {leaderNode ? (
              <>
                <svg aria-hidden width={TEAM_W} height={TEAM_H} style={{ position: "absolute", inset: 0, pointerEvents: "none" }}>
                  {shown.map((m, i) => {
                    const x = i * slotW + slotW / 2;
                    const lx = TEAM_W / 2;
                    const ly = LEADER_Y + 78;
                    const my = MEMBER_Y;
                    return (
                      <path
                        key={m.label}
                        d={`M ${lx} ${ly} C ${lx} ${ly + 34}, ${x} ${my - 34}, ${x} ${my}`}
                        fill="none"
                        stroke="var(--color-ink-tertiary)"
                        strokeWidth={1.2}
                        strokeDasharray="4 4"
                      />
                    );
                  })}
                </svg>
                {/* leader 卡 */}
                <div
                  style={{
                    position: "absolute", left: (TEAM_W - LEADER_W) / 2, top: LEADER_Y, width: LEADER_W,
                    padding: "8px 12px", borderRadius: 10, background: "var(--color-card)",
                    border: "1px solid var(--color-hairline)",
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "center", gap: 8 }}>
                    <NodePill n={leaderNode} />
                    <Badge tone={wfStatusMeta(leaderNode.status).cls === "done" ? "ok" : wfStatusMeta(leaderNode.status).cls === "failed" ? "warn" : "accent"}>
                      {wfStatusMeta(leaderNode.status).label}
                    </Badge>
                  </div>
                  <div style={{ textAlign: "center", fontSize: 11, color: "var(--color-ink-tertiary)", margin: "4px 0 6px" }}>
                    收尾归并{leaderNode.phase ? ` · ${leaderNode.phase}` : ""}
                  </div>
                  <div style={{ display: "flex", justifyContent: "center" }}><WfBar status={leaderNode.status} width="160px" /></div>
                </div>
                {/* 成员行 */}
                {shown.map((m, i) => (
                  <div
                    key={m.label}
                    style={{
                      position: "absolute", left: i * slotW + 4, top: MEMBER_Y, width: slotW - 8,
                      padding: "6px 8px", borderRadius: 8, background: "var(--color-card)",
                      border: "1px solid var(--color-hairline)",
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 5, minHeight: 20, overflow: "hidden" }}>
                      <NodePill n={m} />
                    </div>
                    <div style={{ fontSize: 10, color: "var(--color-ink-tertiary)", margin: "2px 0 4px" }}>{wfStatusMeta(m.status).label}</div>
                    <WfBar status={m.status} />
                  </div>
                ))}
                {overflow > 0 && (
                  <div style={{ position: "absolute", left: shown.length * slotW + 4, top: MEMBER_Y, width: slotW - 8, padding: "6px 8px", fontSize: 11, color: "var(--color-ink-tertiary)", textAlign: "center" }}>
                    +{overflow}
                  </div>
                )}
              </>
            ) : (
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                {shown.map((m) => (
                  <div key={m.label} style={{ width: 150, padding: "6px 8px", borderRadius: 8, background: "var(--color-card)", border: "1px solid var(--color-hairline)" }}>
                    <NodePill n={m} />
                    <div style={{ fontSize: 10, color: "var(--color-ink-tertiary)", margin: "2px 0 4px" }}>{wfStatusMeta(m.status).label}</div>
                    <WfBar status={m.status} />
                  </div>
                ))}
                {overflow > 0 && <div style={{ width: 60, alignSelf: "center", fontSize: 11, color: "var(--color-ink-tertiary)" }}>+{overflow}</div>}
              </div>
            )}
          </div>
        </div>
        <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 8 }}>
          {edges.length > 0
            ? `${edges.length} 条依赖边（$dag 声明, 上游失败 → 下游自动 跳过）· 只读, 节点由 agent 的 JS 定义`
            : "无依赖边（全部并行）· 只读, 节点由 agent 的 JS 定义"}
        </div>
      </div>

      {/* 任务列表 — 按依赖分层, 左→右 */}
      <div style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)", marginBottom: 4 }}>
          任务列表 <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>按依赖分层 · 左→右</span>
        </div>
        {levels.length === 0 && <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)", padding: "12px 0" }}>0 节点（脚本未调用 agent() 或图收集为空）</div>}
        {levels.map((col, li) => (
          <div key={li} style={{ marginTop: li === 0 ? 8 : 14 }}>
            <div style={{ fontSize: 11, fontWeight: 600, color: "var(--color-ink-tertiary)", marginBottom: 6 }}>
              {li === 0 ? `⌘ 无依赖 · 可立即领 ${col.length}/${counts.total}` : `↳ 第 ${li} 层（依赖上一层）· ${col.length}`}
            </div>
            <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
              {col.map((n) => {
                const idx = nodes.indexOf(n) + 1;
                const deps = depOfOf(n.label, edges).filter((d) => d !== n.label);
                const meta = wfStatusMeta(n.status);
                return (
                  <div
                    key={n.label}
                    className="xlb-card-hover"
                    style={{
                      width: 260, padding: "8px 10px", borderRadius: 8,
                      background: "var(--color-raised)", border: "1px solid var(--color-hairline)",
                      borderLeft: `3px solid ${meta.barColor}`, opacity: meta.cls === "skipped" ? 0.65 : 1,
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                      <span style={{ fontSize: 12, fontWeight: 600, color: "var(--color-ink)" }}>#{idx} {n.label}</span>
                      <Badge tone={meta.cls === "done" ? "ok" : meta.cls === "failed" ? "warn" : "accent"}>{meta.label}</Badge>
                      <div style={{ flex: 1 }} />
                      <span style={{ fontSize: 10, color: "var(--color-ink-tertiary)" }}>{n.phase ?? ""}</span>
                    </div>
                    {n.prompt && (
                      <div style={{ fontSize: 11, color: "var(--color-ink-secondary)", marginTop: 3, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {n.prompt}
                      </div>
                    )}
                    <div style={{ display: "flex", alignItems: "center", gap: 6, marginTop: 5, fontSize: 10, color: "var(--color-ink-tertiary)", fontFamily: "ui-monospace, monospace" }}>
                      {n.model ? <span style={{ padding: "0 6px", borderRadius: 999, background: "var(--color-inset)", border: "1px solid var(--color-hairline)" }}>{n.model.split("/").pop()}</span> : null}
                      {deps.length > 0 ? `起点 ← ${deps.join(", ")}` : "起点"}
                      {n.duration != null && <span>· {(n.duration / 1000).toFixed(1)}s</span>}
                    </div>
                    <div style={{ marginTop: 5 }}><WfBar status={n.status} /></div>
                  </div>
                );
              })}
            </div>
          </div>
        ))}
      </div>

      {/* JS 源码（只读查看） */}
      {run.script && (
        <div style={{ ...CARD, padding: "12px 14px" }}>
          <button
            type="button"
            onClick={() => setShowScript((v) => !v)}
            style={{
              fontSize: 12, cursor: "pointer", padding: "3px 12px", borderRadius: 999,
              border: "1px solid var(--color-hairline)", background: "var(--color-inset)",
              color: "var(--color-accent-text)", display: "inline-flex", alignItems: "center", gap: 6,
            }}
          >
            <Braces size={13} aria-hidden />
            {showScript ? "收起 JS 源码" : "查看 JS 源码（agent 所写 · 只读）"}
          </button>
          {showScript && (
            <pre
              style={{
                marginTop: 10, fontSize: 11, lineHeight: 1.6, color: "var(--color-ink-secondary)",
                background: "var(--color-inset)", border: "1px solid var(--color-hairline)",
                borderRadius: 8, padding: "10px 12px", maxHeight: 320, overflow: "auto",
                whiteSpace: "pre-wrap", fontFamily: "ui-monospace, monospace",
              }}
            >
              {run.script}
            </pre>
          )}
        </div>
      )}
      {data.note && <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>{data.note}</div>}
      </>
      )}
    </div>
  );
}

/** 某节点的上游依赖（edges 中 to=label 的 from 集合） */
function depOfOf(label: string, edges: WfEdge[]): string[] {
  return edges.filter((e) => e.to === label).map((e) => e.from);
}
