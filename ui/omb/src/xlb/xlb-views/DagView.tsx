/**
 * DagView — M3 JS DAG 编排面板（真实账本重建, CC-haha 风格面板的主 UI 版）。
 * 数据 = /api/extensions/orchestrate（账本 role=tool + tool=orchestrate 行）：
 * 账本未落 deps → edges 恒 []，节点单列铺、只按 state 着色；无记录 → 空态 + note。
 * 视觉 = OMB 设计系统（CARD + 语义色 CSS 变量，跟随当前 skin）。
 *
 * 任务#3 图化（2026-10-25）：节点区从「DOM 嵌套列」升级为 pan/zoom 画布——
 * 拓扑层 = x 方向列、层内序号 = y 方向行（layoutLevels 垂直居中），依赖边走
 * 全屏 SVG 贝塞尔连线（edgePath：from 右缘中点 → to 左缘中点），几何与缩放
 * 全在 dag-layout.ts 纯函数（参考 OMB team-canvas 的 fitTeams/zoomAt 语义，
 * 不引 reactflow）；节点卡保持 DOM（点击选卡/详情语义不变），画布空白拖拽平移、
 * 滚轮（native passive:false 监听）点锚缩放、右上 ＋－⤢ 控件。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { GitBranch } from "lucide-react";
import {
  type DagNodeStateChange,
  type XlbOrchestrate,
  type XlbOrchRun,
  type XlbOrchTask,
  type XlbOrchRunFull,
  type XlbSessionApi,
  useDagWs,
} from "../xlb-api";
import { CARD, Badge, EmptyState, SectionTitle } from "./ViewKit";
import {
  DAG_MARGIN,
  DAG_NODE_H,
  DAG_NODE_W,
  type DagGeometry,
  type Pt,
  type View,
  edgePath,
  fitView,
  layoutLevels,
  zoomAt,
} from "./dag-layout";

const ST_CLS: Record<string, string> = {
  completed: "done", ok: "done", success: "done", done: "done",
  running: "running", error: "failed", failed: "failed", timeout: "failed",
};
function stCls(state: string): string {
  return ST_CLS[state] ?? "waiting";
}
function stColor(cls: string, accent: string): string {
  if (cls === "done") return "var(--color-success)";
  if (cls === "failed") return "var(--color-danger)";
  if (cls === "running") return accent;
  return "var(--color-ink-tertiary)";
}
function fmtTs(ts: string): string {
  if (!ts) return "—";
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return ts;
  return d.toLocaleString([], { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

/** 详情卡「查看全文」+「重放」最小依赖（XlbSessionApi 结构上满足；测试可喂假对象） */
export type DagViewApi = Pick<
  XlbSessionApi,
  "orchestrateRun" | "listSessions" | "createSession" | "sendChat"
>;

/** 重放指令模板（纯函数, 守卫可直测）：任务描述逐字保留, 只加确定性框定语。 */
export function buildReplayMessage(run: { ts: string; task: string }): string {
  return `请逐字执行以下编排任务（重放 ${run.ts} 的编排, 不要改写任务描述）：\n${run.task}`;
}

/** 重放目标会话选择（纯函数, 守卫可直测）：最近「写入」的会话（updated 缺失 fallback created）。 */
export function pickReplaySession<S extends { id: string; created: number; updated?: number }>(sessions: S[]): string {
  if (sessions.length === 0) return "";
  const t = (s: S) => s.updated ?? s.created;
  return sessions.slice().sort((a, b) => t(b) - t(a))[0]!.id;
}

/** 一条边的画布线段（端点 = 节点缘中点坐标；边色按 to 节点状态）。 */
export interface DagEdgeSeg {
  from: string;
  to: string;
  fp: Pt;
  tp: Pt;
  toState: string;
}

/** 单次 run 的完整图（纯函数, 守卫可直测）：幽灵补位 + 拓扑分层 + 二维几何 + 边段。 */
export function buildRunGraph(run: XlbOrchRun): {
  allTasks: XlbOrchTask[];
  ghosts: XlbOrchTask[];
  levels: XlbOrchTask[][];
  geom: DagGeometry;
  posById: Map<string, Pt>;
  edgeSegs: DagEdgeSeg[];
  depsOf: (id: string) => string[];
  /** 完成口径只算 run.tasks（幽灵不计） */
  doneCount: number;
} {
  const doneCount = run.tasks.filter((t) => stCls(t.state) === "done").length;
  /* 幽灵节点：① 边引用了结果块里没有的任务（B 因 A 失败被拦 → 未执行）→
     补进 DAG 让拓扑完整；② 2026-10-25 declared（tool_args tasks= 段声明的 id）
     里没有任何执行行、也未被边引用的 task（如未传 deps 时被编排门拦截没排上）
     → 同样补位，否则整张图里彻底不可见。两类都不计入"完成"口径。 */
  const knownIds = new Set(run.tasks.map((t) => t.id));
  const ghostIds = new Set<string>();
  for (const e of run.edges) if (!knownIds.has(e.to)) ghostIds.add(e.to);
  const declaredDiff = (run.declared ?? []).filter((id) => !knownIds.has(id) && !ghostIds.has(id));
  const ghosts: XlbOrchTask[] = [
    ...[...ghostIds].map((id) => ({
      id,
      state: "planned",
      summary: "未执行（依赖任务被拦）— 由依赖边重建补位",
    })),
    ...declaredDiff.map((id) => ({
      id,
      state: "planned",
      summary: "声明了但未执行 — 由 task 声明补位（未传依赖或没排上）",
    })),
  ];
  const allTasks: XlbOrchTask[] = [...run.tasks, ...ghosts];
  /* 拓扑分层（deps 已知时多列画；无边 → levels=[全部任务] 单列）：
     level(id) = 0（无依赖）或 1 + max(level(dep))，环/悬空 dep 靠 guard 集兜底不崩 */
  const idSet = new Set(allTasks.map((t) => t.id));
  const depOf = new Map<string, string[]>();
  for (const e of run.edges) {
    if (!idSet.has(e.to) || !idSet.has(e.from)) continue; // 两侧都在（含幽灵）才入层
    depOf.set(e.to, [...(depOf.get(e.to) ?? []), e.from]);
  }
  const levelCache = new Map<string, number>();
  const levelOf = (id: string, guard = new Set<string>()): number => {
    if (levelCache.has(id)) return levelCache.get(id) ?? 0;
    if (guard.has(id)) return 0; // 环 → 截断，不死循环
    guard.add(id);
    const deps = (depOf.get(id) ?? []).filter((d) => idSet.has(d));
    const lv = deps.length ? 1 + Math.max(...deps.map((d) => levelOf(d, guard))) : 0;
    levelCache.set(id, lv);
    return lv;
  };
  const levels: XlbOrchTask[][] = [];
  for (const t of allTasks) {
    const lv = levelOf(t.id);
    (levels[lv] ??= []).push(t);
  }
  /* 二维几何 + 边段（端点坐标缺失的边直接丢弃, 不画假线） */
  const geom = layoutLevels(levels);
  const posById = new Map<string, Pt>();
  levels.forEach((col, li) => col.forEach((t, ri) => posById.set(t.id, geom.levels[li][ri])));
  const stateById = new Map(allTasks.map((t) => [t.id, t.state] as const));
  const edgeSegs = run.edges.flatMap((e): DagEdgeSeg[] => {
    const fp = posById.get(e.from);
    const tp = posById.get(e.to);
    if (!fp || !tp) return [];
    return [{ from: e.from, to: e.to, fp, tp, toState: stateById.get(e.to) ?? "" }];
  });
  return {
    allTasks,
    ghosts,
    levels,
    geom,
    posById,
    edgeSegs,
    depsOf: (id) => depOf.get(id) ?? [],
    doneCount,
  };
}

/** 画布容器固定高（pan/zoom 在内部世界盒上做, 面板自身不撑高） */
const CANVAS_H = 440;

export function DagView({ data, loading, note, api }: {
  data: XlbOrchestrate | null;
  loading: boolean;
  note?: string;
  /** 主 UI 下传 XlbSessionApi → 详情卡「查看全文」（样张页无 api, 按钮隐藏降级） */
  api?: DagViewApi;
}) {
  const [selRun, setSelRun] = useState(0);
  const [selTask, setSelTask] = useState(0);
  const [copied, setCopied] = useState(false);
  const [replayBusy, setReplayBusy] = useState(false);
  const [replayNote, setReplayNote] = useState("");
  const replayTask = async (r: XlbOrchRun) => {
    if (!api) return;
    setReplayBusy(true);
    setReplayNote("");
    try {
      // 归属：重放走会话通道（不建新后端）——取最近「写入」的会话注入; 没有会话再新建一个
      let sid = "";
      try {
        sid = pickReplaySession(await api.listSessions());
      } catch {
        /* list 失败退回新建 */
      }
      if (!sid) sid = (await api.createSession()).id;
      await api.sendChat(sid, buildReplayMessage(r));
      setReplayNote(`重放已送入会话 ${sid.slice(0, 8)} ✓（跑完 DAG 会出现新 run）`);
    } catch (e) {
      setReplayNote(`重放失败：${String(e)}`);
    } finally {
      setReplayBusy(false);
    }
  };
  // 全文状态按 run 键（ts|session_id）存一份；切 run 后旧键失配 → 自动收起
  const [fullKey, setFullKey] = useState("");
  const [fullLoading, setFullLoading] = useState(false);
  const [fullErr, setFullErr] = useState("");
  const [full, setFull] = useState<XlbOrchRunFull | null>(null);

  /* ── DAG 状态机实时订阅 ──
     URL ?runId 指定监控哪个运行；不给则用当前选中 run。
     nodeStates 由本次编排数据首次种子，随后按 WebSocket 增量事件覆盖。 */
  const wsRunId = useMemo(() => {
    if (typeof window === "undefined") return undefined;
    return new URLSearchParams(window.location.search).get("runId") || undefined;
  }, []);
  const monitorRunId = wsRunId ?? (data?.has_data && data.runs.length > 0
    ? `${data.runs[Math.min(selRun, data.runs.length - 1)].ts}|${data.runs[selRun]?.session_id ?? ""}`
    : undefined);

  const [nodeStates, setNodeStates] = useState<Map<string, string>>(new Map());

  // 从当前 run 的 tasks 种子 nodeStates（data / selRun 变化时重种）
  useEffect(() => {
    const run = data?.runs?.[Math.min(selRun, (data.runs?.length ?? 1) - 1)];
    if (!run?.tasks) return;
    const next = new Map<string, string>();
    for (const t of run.tasks) next.set(t.id, t.state);
    setNodeStates(next);
  }, [data, selRun]);

  const handleDagEvent = useCallback((evt: DagNodeStateChange) => {
    const p = evt.payload || {};
    let nextState: string | undefined;
    for (const k of ["state", "status", "new_state", "next_state"]) {
      const v = p[k];
      if (v !== undefined && v !== null) { nextState = String(v); break; }
    }
    if (!nextState) {
      const k2t: Record<string, string> = {
        node_done: "done", node_failed: "failed", checker_fail: "failed",
        verified: "done", queued: "running", ready: "ready", running: "running",
      };
      nextState = k2t[evt.kind] ?? evt.kind;
    }
    setNodeStates((prev) => {
      const n = new Map(prev);
      n.set(evt.node_id, nextState);
      return n;
    });
  }, []);

  const { connected, reconnecting, reconnect } = useDagWs(monitorRunId, (msg) => {
    if (msg.type === "snapshot") {
      const states = msg.data.states as Record<string, string> | undefined;
      if (states) {
        setNodeStates((prev) => {
          const n = new Map(prev);
          for (const [nodeId, st] of Object.entries(states)) n.set(nodeId, String(st));
          return n;
        });
      }
    } else if (msg.type === "event") {
      handleDagEvent(msg.event);
    }
  });

  const openFull = (r: XlbOrchRun) => {
    const key = `${r.ts}|${r.session_id}`;
    setFullKey(key);
    setFullLoading(true);
    setFullErr("");
    setFull(null);
    api
      ?.orchestrateRun(r.ts, r.session_id)
      .then((d) => setFull(d))
      .catch((e) => setFullErr(String(e)))
      .finally(() => setFullLoading(false));
  };

  /* ── 画布视图（pan/zoom）──
     hooks 必须前置于 early-return：data 空/loading 时画布未挂载,
     canvasRef.current 为 null, 两个 effect 空跑；data 到达后按 runKey 重挂。 */
  const [view, setView] = useState<View>({ x: 0, y: 0, scale: 1 });
  const [panning, setPanning] = useState(false);
  const canvasRef = useRef<HTMLDivElement | null>(null);
  const panRef = useRef<{ sx: number; sy: number; ox: number; oy: number } | null>(null);
  const runKey = data?.has_data && data.runs.length > 0
    ? `${data.runs[Math.min(selRun, data.runs.length - 1)].ts}|${data.runs[selRun]?.session_id ?? ""}`
    : "";

  // 滚轮点锚缩放：React onWheel 是 passive 监不了 preventDefault → 原生 passive:false
  useEffect(() => {
    const el = canvasRef.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const rect = el.getBoundingClientRect();
      setView((v) => zoomAt(v, v.scale * (e.deltaY < 0 ? 1.18 : 1 / 1.18), { x: e.clientX - rect.left, y: e.clientY - rect.top }));
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [runKey]);

  // 切 run / 画布挂载 → 内容盒自动 fit（参考 OMB fitTeams：scale∈[0.35,1] 居中）
  useLayoutEffect(() => {
    const el = canvasRef.current;
    if (!el || !runKey) return;
    const g = buildRunGraph(data!.runs[Math.min(selRun, data!.runs.length - 1)]);
    setView(fitView(g.geom.worldW, g.geom.worldH, el.clientWidth, el.clientHeight));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runKey]);

  if (loading && !data) {
    return <div style={CARD}><SectionTitle icon={<GitBranch size={16} />} title="编排" meta="加载中…" /></div>;
  }
  if (!data || !data.has_data) {
    return (
      <div style={CARD}>
        <SectionTitle icon={<GitBranch size={16} />} title="编排" meta="真实账本重建 · 最近 3 次 orchestrate" />
        <EmptyState text="账本里还没有 orchestrate 记录" sub={data?.note ?? note ?? "跑过一次 /orchestrate 后此处即有真实 DAG"} />
      </div>
    );
  }
  const run: XlbOrchRun = data.runs[Math.min(selRun, data.runs.length - 1)];
  const g = buildRunGraph(run);
  const { levels, geom } = g;
  /* 全文状态按 run 键（ts|session_id）存一份；切 run 后旧键失配 → 自动收起 */
  const fullOf = fullKey === `${run.ts}|${run.session_id}` ? full : null;
  const hasDeps = run.edges.length > 0;
  const task = g.allTasks[Math.min(selTask, g.allTasks.length - 1)];

  /* ── pan（画布空白拖拽；节点/按钮 closest("button") 不触发） ── */
  const onPanStart = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    if ((e.target as HTMLElement).closest("button")) return;
    panRef.current = { sx: e.clientX, sy: e.clientY, ox: view.x, oy: view.y };
    e.currentTarget.setPointerCapture(e.pointerId);
    setPanning(true);
  };
  const onPanMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const p = panRef.current;
    if (!p) return;
    setView((v) => ({ ...v, x: p.ox + (e.clientX - p.sx), y: p.oy + (e.clientY - p.sy) }));
  };
  const onPanEnd = () => {
    panRef.current = null;
    setPanning(false);
  };
  const zoomCenter = (f: number) => {
    const el = canvasRef.current;
    if (!el) return;
    setView((v) => zoomAt(v, v.scale * f, { x: el.clientWidth / 2, y: el.clientHeight / 2 }));
  };
  const fitNow = () => {
    const el = canvasRef.current;
    if (el) setView(fitView(geom.worldW, geom.worldH, el.clientWidth, el.clientHeight));
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <SectionTitle
        icon={<GitBranch size={16} />}
        title="编排"
        meta={`真实账本重建 · 最近 ${data.runs.length} 次 · 本次 ${g.doneCount}/${run.tasks.length} 完成`}
      />
      {/* 运行切换 pills */}
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
        {data.runs.map((r, i) => {
          const n = r.tasks.length;
          return (
            <button
              key={`${r.ts}-${r.session_id}`}
              type="button"
              onClick={() => { setSelRun(i); setSelTask(0); }}
              style={{
                fontSize: 12, cursor: "pointer", borderRadius: 999, padding: "4px 12px",
                background: i === selRun ? "var(--color-accent)" : "var(--color-inset)",
                color: i === selRun ? "var(--color-accent-ink)" : "var(--color-ink-secondary)",
                border: `1px solid ${i === selRun ? "var(--color-accent)" : "var(--color-hairline)"}`,
                fontWeight: i === selRun ? 600 : 400,
              }}
            >
              {fmtTs(r.ts)} ✓ {n} 节点
            </button>
          );
        })}
      </div>

      <div style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <span style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)" }}>本次编排任务</span>
          <Badge tone={run.success ? "ok" : "warn"}>{run.success ? "编排成功" : "编排失败"}</Badge>
          {run.task && (
            <button
              type="button"
              onClick={() => {
                navigator.clipboard?.writeText(run.task)
                  .then(() => { setCopied(true); setTimeout(() => setCopied(false), 1500); })
                  .catch(() => {});
              }}
              style={{
                fontSize: 11, cursor: "pointer", padding: "2px 10px", borderRadius: 999,
                border: "1px solid var(--color-hairline)", background: "var(--color-inset)",
                color: copied ? "var(--color-success)" : "var(--color-accent-text)",
              }}
            >
              {copied ? "已复制 ✓" : "复制任务描述"}
            </button>
          )}
          {run.task && api && (
            <button
              type="button"
              onClick={() => { void replayTask(run); }}
              disabled={replayBusy}
              style={{
                fontSize: 11, cursor: replayBusy ? "wait" : "pointer", padding: "2px 10px",
                borderRadius: 999, border: "1px solid var(--color-hairline)",
                background: "var(--color-inset)", color: "var(--color-accent-text)",
              }}
            >
              {replayBusy ? "重放中…" : "重放此编排"}
            </button>
          )}
          {replayNote && (
            <span style={{ fontSize: 11, color: replayNote.startsWith("重放失败") ? "var(--color-danger)" : "var(--color-success)" }}>
              {replayNote}
            </span>
          )}
          <div style={{ flex: 1 }} />
          <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)", fontFamily: "ui-monospace, monospace" }}>
            session {run.session_id.slice(0, 8)}
          </span>
        </div>
        <div style={{ fontSize: 12, color: "var(--color-ink-secondary)", marginTop: 8 }}>{run.task || "（无任务描述）"}</div>
        <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 4 }}>{fmtTs(run.ts)}</div>
      </div>

      {/* DAG 画布（节点 DOM 绝对定位 + 全屏 SVG 依赖边 + pan/zoom） */}
      <div style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 10 }}>
          <span style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)" }}>
            任务节点（{run.tasks.length}{g.ghosts.length > 0 ? ` + ${g.ghosts.length} 未执行` : ""}）
          </span>
          <span style={{ fontSize: 11, padding: "2px 8px", borderRadius: 999, border: `1px solid ${connected ? "var(--color-success)" : reconnecting ? "var(--color-accent-text)" : "var(--color-hairline)"}`, color: connected ? "var(--color-success)" : reconnecting ? "var(--color-accent-text)" : "var(--color-ink-tertiary)", background: "var(--color-inset)", marginLeft: 8 }}>
            {connected ? "● 实时连接" : reconnecting ? "● 重连中…" : "● 未连接"}
            {!connected && reconnecting === false && (
              <button
                type="button"
                onClick={reconnect}
                style={{ marginLeft: 6, fontSize: 11, cursor: "pointer", padding: 0, background: "transparent", border: "none", color: "var(--color-ink-tertiary)" }}
              >重连</button>
            )}
          </span>
          {run.tasks.length === 0 && <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>失败无结果块（参数校验等）→ 0 节点</span>}
        </div>
        <div
          data-testid="dag-canvas"
          ref={canvasRef}
          onPointerDown={onPanStart}
          onPointerMove={onPanMove}
          onPointerUp={onPanEnd}
          onPointerCancel={onPanEnd}
          style={{
            position: "relative", height: CANVAS_H, overflow: "hidden",
            background: "var(--color-inset)", border: "1px solid var(--color-hairline)",
            borderRadius: 8, cursor: panning ? "grabbing" : "grab", touchAction: "none",
          }}
        >
          {/* 世界盒：pan/zoom 全在这一个 transform 上（参考 OMB data-canvas-world） */}
          <div
            style={{
              position: "absolute", left: 0, top: 0,
              width: geom.worldW, height: geom.worldH,
              transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})`,
              transformOrigin: "0 0",
            }}
          >
            {hasDeps && g.edgeSegs.length > 0 && (
              <svg
                aria-hidden
                width={geom.worldW}
                height={geom.worldH}
                style={{ position: "absolute", left: 0, top: 0, overflow: "visible", pointerEvents: "none" }}
              >
                {g.edgeSegs.map((s) => (
                  <path
                    key={`${s.from}→${s.to}`}
                    d={edgePath(s.fp, s.tp)}
                    fill="none"
                    stroke={
                      stCls(s.toState) === "failed" ? "var(--color-danger)"
                        : stCls(s.toState) === "done" ? "var(--color-ink-tertiary)"
                        : "var(--color-accent-text)"
                    }
                    strokeWidth={1.5}
                    strokeLinecap="round"
                    strokeDasharray={stCls(s.toState) === "waiting" ? "5 4" : undefined}
                  />
                ))}
              </svg>
            )}
            {/* 列头层标签（只有画边时才标拓扑层） */}
            {hasDeps && geom.levels.map((col, li) => col.length > 0 ? (
              <div
                key={`lab-${li}`}
                style={{ position: "absolute", left: col[0].x, top: DAG_MARGIN, fontSize: 11, color: "var(--color-ink-tertiary)", pointerEvents: "none" }}
              >
                {li === 0 ? "⌘ 起点（无依赖）" : `↳ 第 ${li} 层（依赖上一层）`}
              </div>
            ) : null)}
            {/* 节点卡（DOM 绝对定位；点击选卡语义不变, 拖拽从卡上不启 pan） */}
            {levels.map((col, li) =>
              col.map((t, ri) => {
                const i = g.allTasks.indexOf(t);
                const nodeState = nodeStates.get(t.id) ?? t.state;
                const cls = stCls(nodeState);
                const c = stColor(cls, "var(--color-accent)");
                const sel = i === selTask;
                const deps = g.depsOf(t.id);
                const pos = geom.levels[li][ri];
                return (
                  <button
                    key={t.id}
                    type="button"
                    onClick={() => setSelTask(i)}
                    onPointerDown={(e) => e.stopPropagation()}
                    className="xlb-card-hover"
                    style={{
                      position: "absolute", left: pos.x, top: pos.y,
                      width: DAG_NODE_W, height: DAG_NODE_H, overflow: "hidden",
                      textAlign: "left", cursor: "pointer", padding: "8px 10px",
                      borderRadius: 8,
                      background: sel ? "var(--color-raised)" : "var(--color-card)",
                      border: `1px solid ${sel ? "var(--color-accent)" : "var(--color-hairline)"}`,
                      borderLeft: `3px solid ${c}`,
                      opacity: cls === "waiting" ? 0.75 : 1,
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                      <code style={{ fontFamily: "ui-monospace, monospace", fontSize: 12, color: "var(--color-ink)" }}>{t.id}</code>
                      <Badge tone={cls === "done" ? "ok" : cls === "failed" ? "warn" : "accent"}>
                        {cls === "done" ? "✓ 完成" : cls === "failed" ? "✗ 失败" : cls === "running" ? "运行中" : nodeState === "planned" ? "未执行" : nodeState}
                      </Badge>
                    </div>
                    {deps.length > 0 && (
                      <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 3, fontFamily: "ui-monospace, monospace" }}>
                        依赖 ← {deps.join(", ")}
                      </div>
                    )}
                    {t.summary && (
                      <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 4 }}>
                        {t.summary.length > 120 ? t.summary.slice(0, 120) + "…" : t.summary}
                      </div>
                    )}
                    {t.summary && t.summary.length > 120 && (
                      <button
                        type="button"
                        onClick={() => setSelTask(i)}
                        style={{
                          marginTop: 5, fontSize: 11, cursor: "pointer", padding: "2px 8px",
                          borderRadius: 999, border: "1px solid var(--color-hairline)",
                          background: "var(--color-inset)", color: "var(--color-accent-text)",
                        }}
                      >
                        看详情 →
                      </button>
                    )}
                  </button>
                );
              }),
            )}
          </div>
          {/* 缩放控件（右上） */}
          <div style={{ position: "absolute", top: 8, right: 8, display: "flex", gap: 4, zIndex: 2 }}>
            {[
              ["＋", () => zoomCenter(1.25)],
              ["－", () => zoomCenter(0.8)],
              ["⤢", fitNow],
            ].map(([label, fn]) => (
              <button
                key={String(label)}
                type="button"
                onClick={(e) => { e.stopPropagation(); (fn as () => void)(); }}
                title={label === "＋" ? "放大" : label === "－" ? "缩小" : "适应画布"}
                style={{
                  width: 28, height: 28, borderRadius: 8, cursor: "pointer",
                  border: "1px solid var(--color-hairline)", background: "var(--color-card)",
                  color: "var(--color-ink-secondary)", fontSize: 13,
                }}
              >
                {String(label)}
              </button>
            ))}
          </div>
          {g.allTasks.length === 0 && !hasDeps && (
            <div style={{ position: "absolute", inset: 0, display: "grid", placeItems: "center", pointerEvents: "none" }}>
              <span style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>失败无结果块（参数校验等）→ 0 节点</span>
            </div>
          )}
        </div>
        <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 10 }}>
          {hasDeps
            ? `${run.edges.length} 条依赖边 · 账本 tool_args 真重建（拓扑 ${levels.length} 层 · 画布内拖拽平移 / 滚轮缩放）`
            : run.deps_known === false
              ? "deps 未落账 → 无法画边；跑一次新版 orchestrate（账本记 depends_on）后自动多列"
              : "本次编排无依赖边（全部并行）"}
        </div>
      </div>

      {task && (
        <div style={{ ...CARD, padding: "12px 14px" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <span style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)" }}>node · {task.id}</span>
            <div style={{ flex: 1 }} />
            <Badge tone={stCls(task.state) === "done" ? "ok" : stCls(task.state) === "failed" ? "warn" : "accent"}>
              {task.state === "planned" ? "未执行" : task.state}
            </Badge>
          </div>
          <div style={{ fontSize: 12, color: "var(--color-ink-secondary)", marginTop: 8, whiteSpace: "pre-wrap", lineHeight: 1.7 }}>
            {task.summary || "（无正文摘要）"}
          </div>
          {task.summary && task.summary.endsWith("…") && (
            <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 4 }}>
              正文超过 4000 字已截断{api ? "（点「查看全文」展开账本原文）" : "（完整正文见账本 role=tool 行）"}
            </div>
          )}
          {api && task.summary && task.summary.length > 200 && (
            <div style={{ marginTop: 8, display: "flex", flexDirection: "column", gap: 6 }}>
              <button
                type="button"
                onClick={() => {
                  if (fullOf) {
                    setFullKey(""); // 收起（不重取）
                  } else {
                    openFull(run);
                  }
                }}
                disabled={fullLoading}
                style={{
                  alignSelf: "flex-start", fontSize: 12, cursor: fullLoading ? "wait" : "pointer",
                  padding: "3px 12px", borderRadius: 999, border: "1px solid var(--color-hairline)",
                  background: "var(--color-inset)", color: "var(--color-accent-text)",
                }}
              >
                {fullOf ? "收起全文" : fullLoading ? "正在展开全文…" : "查看全文"}
              </button>
              {fullErr && (
                <div style={{ fontSize: 11, color: "var(--color-danger)" }}>全文展开失败：{fullErr}</div>
              )}
              {fullOf && !fullErr && (
                fullOf.found ? (
                  <>
                    <div
                      style={{
                        fontSize: 12, color: "var(--color-ink-secondary)", whiteSpace: "pre-wrap",
                        lineHeight: 1.6, maxHeight: 320, overflow: "auto", padding: "8px 10px",
                        background: "var(--color-inset)", border: "1px solid var(--color-hairline)",
                        borderRadius: 8, fontFamily: "ui-monospace, monospace",
                      }}
                    >
                      {fullOf.content}
                    </div>
                    {fullOf.truncated_full && (
                      <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>全文超过 50000 字已截断（账本原文仍完整，端点按上限截断）</div>
                    )}
                  </>
                ) : (
                  <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>{fullOf.note ?? "账本里找不到该 run"}</div>
                )
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
