/**
 * GoalLoopView — 外层循环（/goal 一次性 · /loop 事件触发）网页能力面板。
 *
 * 数据 = GET /api/goal-loop/loops（LoopManager + loop_continuation 账本）：
 * 把 CLI 独享的 /goal、/loop 状态机搬到网页版，三层之一（后端路由 / 常驻驱动 / 本前端面板）。
 *
 * 单一来源（不重造）：任务/条件的 done/satisfied、iteration、exit_reason、watch 全来自后端
 * XlbLoop；本视图只做展示 + 交互（新建 / 立即 tick / 追加 / 停止），动作走 api.startLoop /
 * tickLoop / addLoop / stopLoop，改完调 onLoopsChanged 重拉。
 *
 * 顶部：驱动状态灯（开/关 + env 名，默认关对齐 CLI 红线）+ 刷新钮。
 * 新建：任务 + 验收条件 + watch(/loop) 复选 + max_iterations + 发起。
 * 列表：循环卡（loop_id 前 8、iter/max、done/watch、exit_reason、任务 ✅/❌、条件 ✅/❌）。
 * 选中详情：立即 tick / 追加任务 / 追加条件 / 停止。
 */
import { useState, type CSSProperties } from "react";
import { Target, Plus, Play, Square, RefreshCw, CheckCircle2, XCircle, Zap, ListChecks, Power } from "lucide-react";
import {
  type XlbLoop,
  type XlbLoopCondition,
  type XlbLoopTask,
  type XlbGoalLoopDriver,
  type XlbSessionApi,
} from "../xlb-api";
import { CARD, Badge, EmptyState, SectionTitle, PILL } from "./ViewKit";

/** 状态徽标语义色（纯展示，走 ViewKit Badge tone） */
function loopTone(loop: XlbLoop): "ok" | "warn" | "accent" | "default" {
  if (loop.done) return loop.exit_reason === "all_done" ? "ok" : "warn";
  if (loop.pending === false) return "warn";
  return loop.watch ? "accent" : "default";
}

function shortId(lid: string): string {
  return lid ? lid.slice(0, 8) : "—";
}

const FIELD: CSSProperties = {
  width: "100%",
  boxSizing: "border-box",
  padding: "7px 10px",
  fontSize: 13,
  fontFamily: "inherit",
  color: "var(--color-ink)",
  background: "var(--color-inset)",
  border: "1px solid var(--color-hairline)",
  borderRadius: 8,
  outline: "none",
};

const BTN: CSSProperties = {
  display: "inline-flex",
  alignItems: "center",
  gap: 5,
  cursor: "pointer",
  fontSize: 12,
  fontWeight: 500,
  padding: "5px 12px",
  borderRadius: 8,
  border: "1px solid var(--color-hairline)",
  background: "var(--color-inset)",
  color: "var(--color-ink-secondary)",
};

function TaskLine({ t }: { t: XlbLoopTask }) {
  return (
    <div style={{ display: "flex", alignItems: "flex-start", gap: 6, fontSize: 12, color: t.done ? "var(--color-ink-secondary)" : "var(--color-ink)" }}>
      {t.done
        ? <CheckCircle2 size={13} style={{ color: "var(--color-success, #3f9d6b)", flexShrink: 0, marginTop: 1 }} aria-hidden />
        : <XCircle size={13} style={{ color: "var(--color-ink-tertiary)", flexShrink: 0, marginTop: 1 }} aria-hidden />}
      <span style={{ textDecoration: t.done ? "line-through" : "none", overflowWrap: "anywhere" }}>{t.desc}</span>
    </div>
  );
}

function CondLine({ c }: { c: XlbLoopCondition }) {
  return (
    <div style={{ display: "flex", alignItems: "flex-start", gap: 6, fontSize: 11, color: c.satisfied ? "var(--color-ink-tertiary)" : "var(--color-ink-secondary)" }}>
      {c.satisfied
        ? <CheckCircle2 size={12} style={{ color: "var(--color-success, #3f9d6b)", flexShrink: 0, marginTop: 1 }} aria-hidden />
        : <Zap size={12} style={{ color: "var(--color-warning, #c78a2c)", flexShrink: 0, marginTop: 1 }} aria-hidden />}
      <span style={{ textDecoration: c.satisfied ? "line-through" : "none", overflowWrap: "anywhere" }}>{c.desc}</span>
    </div>
  );
}

export function GoalLoopView({
  loops,
  loading,
  note,
  api,
  driver,
  onLoopsChanged,
}: {
  loops: XlbLoop[];
  loading: boolean;
  note?: string;
  api: XlbSessionApi;
  driver: XlbGoalLoopDriver | null;
  onLoopsChanged?: () => void;
}) {
  const [selected, setSelected] = useState<string>("");
  const [newTask, setNewTask] = useState("");
  const [newCond, setNewCond] = useState("");
  const [watch, setWatch] = useState(false);
  const [maxIter, setMaxIter] = useState(10);
  const [adding, setAdding] = useState<{ loopId: string; task: string; cond: string; show: boolean }>({ loopId: "", task: "", cond: "", show: false });
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);

  const sel = loops.find((l) => l.loop_id === selected) ?? null;
  const anyBusy = busy;

  async function create() {
    const task = newTask.trim();
    if (!task) { setErr("任务不能为空"); return; }
    setBusy(true); setErr("");
    try {
      const r = await api.startLoop({
        task,
        condition: newCond.trim() || undefined,
        watch,
        max_iterations: maxIter,
        run_now: true,
      });
      setSelected(r.loop_id);
      setNewTask(""); setNewCond(""); setWatch(false); setMaxIter(10);
      onLoopsChanged?.();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function act(fn: () => Promise<unknown>) {
    setBusy(true); setErr("");
    try {
      await fn();
      onLoopsChanged?.();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  function openAdd(loopId: string) {
    setAdding({ loopId, task: "", cond: "", show: true });
  }

  async function submitAdd() {
    const { loopId, task, cond } = adding;
    if (!task.trim() && !cond.trim()) return;
    setBusy(true); setErr("");
    try {
      await api.addLoop(loopId, { task: task.trim() || undefined, condition: cond.trim() || undefined });
      setAdding((a) => ({ ...a, task: "", cond: "", show: false }));
      onLoopsChanged?.();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const driverOn = driver?.enabled ?? false;
  const driverRunning = driver?.running ?? false;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <SectionTitle
        icon={<Target size={16} aria-hidden />}
        title="目标 / 循环"
        meta="外层循环：/goal 一次性自检 · /loop 事件触发（watch 驱动）"
      />

      {/* 驱动状态灯 + 刷新 */}
      <div style={{ ...CARD, padding: "10px 14px", display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
        <Badge tone={driverRunning ? "accent" : "default"}>
          <Power size={11} aria-hidden />
          watch 驱动 {driverRunning ? "运行中" : driverOn ? "已开（等首拍）" : "关（默认）"}
        </Badge>
        {driver && (
          <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)", fontFamily: "ui-monospace, monospace" }}>
            env {driver.env} · 间隔 {Math.round(driver.interval_s)}s
          </span>
        )}
        {!driverOn && (
          <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>驱动默认关（对齐 CLI 红线），手动「立即 tick」不受此开关限制</span>
        )}
        <div style={{ flex: 1 }} />
        <button type="button" style={BTN} disabled={anyBusy} onClick={() => onLoopsChanged?.()}>
          <RefreshCw size={12} aria-hidden /> 刷新
        </button>
      </div>

      {/* 新建循环 */}
      <div style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)", marginBottom: 8, display: "flex", alignItems: "center", gap: 6 }}>
          <Plus size={14} aria-hidden /> 新建循环
        </div>
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          <input value={newTask} onChange={(e) => setNewTask(e.target.value)} placeholder="任务描述（必填，如：把 README 写完并跑通自测）" style={FIELD} />
          <input value={newCond} onChange={(e) => setNewCond(e.target.value)} placeholder="验收条件（可选，如：所有检查通过）" style={FIELD} />
          <div style={{ display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap" }}>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12, cursor: "pointer", color: "var(--color-ink-secondary)" }}>
              <input type="checkbox" checked={watch} onChange={(e) => setWatch(e.target.checked)} style={{ margin: 0 }} />
              /loop 事件触发（watch，进常驻驱动）
            </label>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12, color: "var(--color-ink-secondary)" }}>
              最大迭代
              <input
                type="number"
                min={1}
                max={200}
                value={maxIter}
                onChange={(e) => setMaxIter(Math.max(1, Math.min(200, Number(e.target.value) || 10)))}
                style={{ ...FIELD, width: 64 }}
              />
            </label>
            <div style={{ flex: 1 }} />
            <button type="button" style={{ ...BTN, borderColor: "var(--color-accent)", color: "var(--color-accent)" }} disabled={anyBusy} onClick={() => void create()}>
              <Play size={12} aria-hidden /> {anyBusy ? "发起中…" : "发起循环"}
            </button>
          </div>
        </div>
      </div>

      {/* 循环列表 */}
      {loading && loops.length === 0 ? (
        <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>加载中…</div>
      ) : loops.length === 0 ? (
        <div style={CARD}>
          <EmptyState text="还没有外层循环" sub="上面新建一个（/goal 一次性自检，或 /loop 事件触发）" />
        </div>
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(280px, 1fr))", gap: 10 }}>
          {loops.map((l) => (
            <div
              key={l.loop_id}
              onClick={() => { setSelected(l.loop_id); openAdd(l.loop_id); }}
              className="xlb-card-hover"
              style={{
                ...CARD,
                padding: "10px 12px",
                cursor: "pointer",
                borderLeft: `3px solid ${l.done ? "var(--color-ink-tertiary)" : "var(--color-accent)"}`,
                outline: l.loop_id === selected ? "1px solid var(--color-accent)" : "none",
              }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <code style={{ fontFamily: "ui-monospace, monospace", fontSize: 12, fontWeight: 600, color: "var(--color-ink)" }}>
                  {shortId(l.loop_id)}
                </code>
                <Badge tone={loopTone(l)}>
                  {l.done ? (l.exit_reason === "all_done" ? "完成" : "终态") : l.watch ? "watch 待触发" : "在途"}
                </Badge>
                {l.watch && <Badge tone="accent">/loop</Badge>}
                <div style={{ flex: 1 }} />
                <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>{l.iteration}/{l.max_iterations}</span>
              </div>

              {l.tasks.length > 0 && (
                <div style={{ marginTop: 8, display: "flex", flexDirection: "column", gap: 3 }}>
                  {l.tasks.slice(0, 4).map((t, i) => <TaskLine key={i} t={t} />)}
                  {l.tasks.length > 4 && <div style={{ fontSize: 10, color: "var(--color-ink-tertiary)" }}>+{l.tasks.length - 4} 任务</div>}
                </div>
              )}
              {l.conditions.length > 0 && (
                <div style={{ marginTop: 6, display: "flex", flexDirection: "column", gap: 3 }}>
                  <div style={{ fontSize: 10, fontWeight: 600, color: "var(--color-ink-tertiary)", display: "inline-flex", alignItems: "center", gap: 4 }}>
                    <ListChecks size={11} aria-hidden /> 验收条件
                  </div>
                  {l.conditions.slice(0, 3).map((c, i) => <CondLine key={i} c={c} />)}
                  {l.conditions.length > 3 && <div style={{ fontSize: 10, color: "var(--color-ink-tertiary)" }}>+{l.conditions.length - 3} 条件</div>}
                </div>
              )}
              {l.exit_reason && !l.done && (
                <div style={{ marginTop: 6, fontSize: 11, color: "var(--color-danger)", fontFamily: "ui-monospace, monospace" }}>{l.exit_reason}</div>
              )}
            </div>
          ))}
        </div>
      )}

      {/* 选中详情：操作区 */}
      {sel && (
        <div style={{ ...CARD, padding: "12px 14px" }}>
          <div style={{ fontSize: 13, fontWeight: 600, color: "var(--color-ink)", marginBottom: 8, display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
            <Target size={14} aria-hidden />
            <code style={{ fontFamily: "ui-monospace, monospace", fontSize: 12 }}>{sel.loop_id}</code>
            <Badge tone={loopTone(sel)}>{sel.done ? "终态" : "在途"}</Badge>
            <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>iter {sel.iteration}/{sel.max_iterations} · session {sel.session_id || "—"}</span>
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", marginBottom: 10 }}>
            <button type="button" style={BTN} disabled={anyBusy || sel.done} onClick={() => act(() => api.tickLoop(sel.loop_id))}>
              <Zap size={12} aria-hidden /> 立即 tick 一轮
            </button>
            <button type="button" style={BTN} disabled={anyBusy} onClick={() => openAdd(sel.loop_id)}>
              <Plus size={12} aria-hidden /> 追加任务/条件
            </button>
            <button
              type="button"
              style={{ ...BTN, borderColor: "var(--color-danger)", color: "var(--color-danger)" }}
              disabled={anyBusy || sel.done}
              onClick={() => act(() => api.stopLoop(sel.loop_id))}
            >
              <Square size={12} aria-hidden /> 停止
            </button>
            {err && <span style={{ fontSize: 11, color: "var(--color-danger)" }}>{err}</span>}
          </div>

          {adding.show && adding.loopId === sel.loop_id && (
            <div style={{ ...PILL, padding: "10px 12px", borderRadius: 10, display: "flex", flexDirection: "column", gap: 8 }}>
              <input value={adding.task} onChange={(e) => setAdding((a) => ({ ...a, task: e.target.value }))} placeholder="追加任务（可空）" style={FIELD} />
              <input value={adding.cond} onChange={(e) => setAdding((a) => ({ ...a, cond: e.target.value }))} placeholder="追加验收条件（可空）" style={FIELD} />
              <div style={{ display: "flex", gap: 8 }}>
                <button type="button" style={BTN} disabled={anyBusy} onClick={() => void submitAdd()}>
                  <Plus size={12} aria-hidden /> 追加
                </button>
                <button type="button" style={BTN} onClick={() => setAdding((a) => ({ ...a, show: false }))}>取消</button>
              </div>
            </div>
          )}
        </div>
      )}

      {note && <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>{note}</div>}
    </div>
  );
}
