/**
 * AutomationsView — 自动化面板（对标 OpenMausBot 的 Automations）。
 *
 * 两个 tab：
 *  - 定时计划：GET/POST/DELETE /api/schedule/*（api/scheduler.py, cron/interval/date）
 *  - Webhook：GET/POST/DELETE /api/webhook/*（网关 /api/webhook 别名 → 原生 /webhook）
 *
 * 后端 REST 已存在（2026-11-25 /schedule + webhook），本视图只做可视化入口 + 交互。
 * 数据单一来源：XlbSchedule / XlbWebhook 全来自后端；本视图只展示与调 api.* 动作后
 * 调 onChanged 重拉。所有颜色走 CSS 变量，随皮肤切换即时生效。
 */
import { useState, type CSSProperties } from "react";
import { CalendarClock, Webhook as WebhookIcon, Plus, Trash2, Power, Clock, Zap, History, RotateCcw } from "lucide-react";
import {
  type XlbSchedule,
  type XlbScheduleDriver,
  type XlbWebhook,
  type XlbCheckpoint,
  type XlbCheckpointDiff,
  type XlbSessionApi,
} from "../xlb-api";
import { CARD, Badge, EmptyState, SectionTitle, PILL } from "./ViewKit";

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

const BTN_PRIMARY: CSSProperties = {
  ...BTN,
  background: "var(--color-accent)",
  color: "var(--color-ink-inverse, #fff)",
  borderColor: "transparent",
};

function shortId(id: string): string {
  return id ? id.slice(0, 8) : "—";
}

type Tab = "schedule" | "webhook" | "checkpoint";

export function AutomationsView({
  schedules,
  webhooks,
  checkpoints,
  driver,
  loading,
  note,
  api,
  onChanged,
}: {
  schedules: XlbSchedule[];
  webhooks: XlbWebhook[];
  checkpoints: XlbCheckpoint[];
  driver: XlbScheduleDriver | null;
  loading: boolean;
  note?: string;
  api: XlbSessionApi;
  onChanged?: () => void;
}) {
  const [tab, setTab] = useState<Tab>("schedule");
  const [trigger, setTrigger] = useState("cron");
  const [expr, setExpr] = useState("");
  const [task, setTask] = useState("");
  const [secret, setSecret] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [ckptLabel, setCkptLabel] = useState("");
  const [armRestore, setArmRestore] = useState("");
  const [diff, setDiff] = useState<XlbCheckpointDiff | null>(null);

  async function addSchedule() {
    if (!expr.trim() || !task.trim()) { setErr("表达式和任务不能为空"); return; }
    setBusy(true); setErr("");
    try {
      await api.addSchedule({ trigger, expr: expr.trim(), task: task.trim() });
      setExpr(""); setTask("");
      onChanged?.();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function addWebhook() {
    if (!task.trim()) { setErr("任务不能为空"); return; }
    setBusy(true); setErr("");
    try {
      await api.addWebhook({ task: task.trim(), secret: secret.trim() || undefined });
      setTask(""); setSecret("");
      onChanged?.();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function saveCheckpoint() {
    setBusy(true); setErr("");
    try {
      await api.createCheckpoint({ label: ckptLabel.trim() || undefined });
      setCkptLabel("");
      onChanged?.();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function showDiff(cid: string) {
    try {
      setDiff(await api.diffCheckpoint(cid, {}));
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  async function doRestore(cid: string) {
    if (armRestore !== cid) {
      setArmRestore(cid);
      setErr("再次点「确认回滚」执行；仅恢复已跟踪文件，不删后来新建的文件。");
      return;
    }
    setBusy(true); setErr("");
    try {
      const r = await api.restoreCheckpoint(cid, { confirm: true });
      if (r.restored) { setArmRestore(""); onChanged?.(); }
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function toggleSchedule(s: XlbSchedule) {
    try {
      await api.enableSchedule(s.id, !s.enabled);
      onChanged?.();
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  async function toggleWebhook(w: XlbWebhook) {
    try {
      await api.enableWebhook(w.id, !w.enabled);
      onChanged?.();
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  async function removeSchedule(s: XlbSchedule) {
    try {
      await api.removeSchedule(s.id);
      onChanged?.();
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  async function removeWebhook(w: XlbWebhook) {
    try {
      await api.removeWebhook(w.id);
      onChanged?.();
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  return (
    <div style={{ maxWidth: 860, margin: "0 auto", padding: "8px 2px 40px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 14 }}>
        <SectionTitle
          icon={<Zap size={16} aria-hidden />}
          title="自动化"
          meta="定时计划 + Webhook 触发"
        />
        {driver ? (
          <span style={{ ...PILL, color: driver.started ? "var(--color-success, #3f9d6b)" : "var(--color-ink-tertiary)" }}>
            {driver.started ? "调度器运行中" : `调度器未启动 (${driver.env || "XIAOLEI_SCHEDULER"}=1 开)`}
          </span>
        ) : null}
      </div>

      {note ? <div style={{ fontSize: 12, color: "var(--color-warning, #c78a2c)", marginBottom: 10 }}>{note}</div> : null}
      {err ? <div style={{ fontSize: 12, color: "var(--color-danger, #c0392b)", marginBottom: 10 }}>{err}</div> : null}

      {/* tab 切换 */}
      <div style={{ display: "flex", gap: 6, marginBottom: 14 }}>
        <button type="button" onClick={() => setTab("schedule")} aria-pressed={tab === "schedule"}
          style={tab === "schedule" ? BTN_PRIMARY : BTN}>
          <CalendarClock size={14} aria-hidden /> 定时计划 ({schedules.length})
        </button>
        <button type="button" onClick={() => setTab("webhook")} aria-pressed={tab === "webhook"}
          style={tab === "webhook" ? BTN_PRIMARY : BTN}>
          <WebhookIcon size={14} aria-hidden /> Webhook ({webhooks.length})
        </button>
        <button type="button" onClick={() => setTab("checkpoint")} aria-pressed={tab === "checkpoint"}
          style={tab === "checkpoint" ? BTN_PRIMARY : BTN}>
          <History size={14} aria-hidden /> 快照回滚 ({checkpoints.length})
        </button>
      </div>

      {tab === "schedule" ? (
        <>
          <div style={{ ...CARD, padding: 14, marginBottom: 14 }}>
            <SectionTitle icon={<Plus size={14} aria-hidden />} title="新建计划" />
            <div style={{ display: "grid", gridTemplateColumns: "100px 1fr", gap: 8 }}>
              <select value={trigger} onChange={(e) => setTrigger(e.target.value)} style={FIELD} aria-label="触发器">
                <option value="cron">cron</option>
                <option value="interval">interval</option>
                <option value="date">date</option>
              </select>
              <input value={expr} onChange={(e) => setExpr(e.target.value)} style={FIELD}
                placeholder={trigger === "cron" ? "*/5 * * * *" : trigger === "interval" ? "3600（秒）" : "2026-12-01T09:00:00+08:00"} />
              <input value={task} onChange={(e) => setTask(e.target.value)} style={FIELD}
                placeholder="到点后派发的任务描述" data-xlb-automation-task />
            </div>
            <div style={{ marginTop: 10 }}>
              <button type="button" onClick={() => void addSchedule()} disabled={busy} style={BTN_PRIMARY}>
                <Plus size={14} aria-hidden /> 添加计划
              </button>
            </div>
          </div>

          {loading && schedules.length === 0 ? <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>加载中…</div> : null}
          {!loading && schedules.length === 0 ? <EmptyState text="暂无定时计划" sub="用上方表单添加 cron / interval / date 计划" /> : null}
          <div style={{ display: "grid", gap: 10 }}>
            {schedules.map((s) => (
              <div key={s.id} style={{ ...CARD, padding: 12 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6 }}>
                  <Badge tone={s.done ? "default" : s.enabled ? "ok" : "warn"}>
                    {s.done ? "已完成" : s.enabled ? "启用" : "停用"}
                  </Badge>
                  <span style={{ ...PILL }}>{s.trigger}: {s.expr}</span>
                  <span style={{ marginLeft: "auto", fontSize: 11, color: "var(--color-ink-tertiary)", fontFamily: "monospace" }}>{shortId(s.id)}</span>
                </div>
                <div style={{ fontSize: 13, color: "var(--color-ink)", overflowWrap: "anywhere", marginBottom: 8 }}>{s.task}</div>
                <div style={{ display: "flex", alignItems: "center", gap: 12, fontSize: 11, color: "var(--color-ink-tertiary)" }}>
                  <span><Clock size={11} aria-hidden /> 下次 {s.next_run ?? "—"}</span>
                  <span>已跑 {s.run_count}{s.max_runs != null ? `/${s.max_runs}` : ""}</span>
                  <button type="button" onClick={() => void toggleSchedule(s)} style={{ ...BTN, marginLeft: "auto" }}>
                    <Power size={12} aria-hidden /> {s.enabled ? "停用" : "启用"}
                  </button>
                  <button type="button" onClick={() => void removeSchedule(s)} style={BTN} aria-label="删除计划">
                    <Trash2 size={12} aria-hidden />
                  </button>
                </div>
              </div>
            ))}
          </div>
        </>
      ) : tab === "checkpoint" ? (
        <>
          <div style={{ ...CARD, padding: 14, marginBottom: 14 }}>
            <SectionTitle icon={<History size={14} aria-hidden />} title="存一版快照" meta="影子 git，不碰用户 .git" />
            <div style={{ display: "flex", gap: 8 }}>
              <input value={ckptLabel} onChange={(e) => setCkptLabel(e.target.value)} style={FIELD}
                placeholder="标签（可选，如「改完 checkpoints 模块」）" data-xlb-checkpoint-label />
              <button type="button" onClick={() => void saveCheckpoint()} disabled={busy} style={BTN_PRIMARY}>
                <Plus size={14} aria-hidden /> 存快照
              </button>
            </div>
          </div>

          {!loading && checkpoints.length === 0 ? <EmptyState text="暂无快照" sub="用上方按钮存一版；自动快照需 XIAOLEI_CHECKPOINTS=1" /> : null}
          <div style={{ display: "grid", gap: 10 }}>
            {checkpoints.map((c) => (
              <div key={c.id} style={{ ...CARD, padding: 12 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6 }}>
                  <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)", fontFamily: "monospace" }}>{shortId(c.id)}</span>
                  <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>{c.ts}</span>
                  <button type="button" onClick={() => void showDiff(c.id)} style={{ ...BTN, marginLeft: "auto" }}>
                    看变化
                  </button>
                  <button type="button" onClick={() => void doRestore(c.id)} disabled={busy}
                    style={{ ...BTN, color: armRestore === c.id ? "var(--color-danger, #c0392b)" : "var(--color-ink-secondary)" }}>
                    <RotateCcw size={12} aria-hidden /> {armRestore === c.id ? "确认回滚" : "回滚"}
                  </button>
                </div>
                <div style={{ fontSize: 13, color: "var(--color-ink)", overflowWrap: "anywhere" }}>{c.label}</div>
                <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 4 }}>{c.workdir}</div>
              </div>
            ))}
          </div>
          {diff ? (
            <div style={{ ...CARD, padding: 12, marginTop: 12 }}>
              <SectionTitle title="快照之后的变化" meta={`${diff.lines.length} 项`} />
              {!diff.ok ? <div style={{ fontSize: 12, color: "var(--color-warning, #c78a2c)" }}>{diff.note}</div> : null}
              {diff.lines.length === 0 ? <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>无变更</div> : null}
              {diff.lines.map((ln, i) => (
                <div key={i} style={{ fontSize: 12, fontFamily: "monospace", color: "var(--color-ink-secondary)", overflowWrap: "anywhere" }}>{ln}</div>
              ))}
            </div>
          ) : null}
        </>
      ) : (
        <>
          <div style={{ ...CARD, padding: 14, marginBottom: 14 }}>
            <SectionTitle icon={<Plus size={14} aria-hidden />} title="新建 Webhook" />
            <div style={{ display: "grid", gap: 8 }}>
              <input value={task} onChange={(e) => setTask(e.target.value)} style={FIELD}
                placeholder="触发后派发的任务描述" data-xlb-webhook-task />
              <input value={secret} onChange={(e) => setSecret(e.target.value)} style={FIELD}
                placeholder="Secret（可选，外部请求需带 X-Webhook-Secret）" />
            </div>
            <div style={{ marginTop: 10 }}>
              <button type="button" onClick={() => void addWebhook()} disabled={busy} style={BTN_PRIMARY}>
                <Plus size={14} aria-hidden /> 添加 Webhook
              </button>
            </div>
          </div>

          {loading && webhooks.length === 0 ? <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>加载中…</div> : null}
          {!loading && webhooks.length === 0 ? <EmptyState text="暂无 Webhook" sub="添加后外部 HTTP 打到 /webhook/{id} 即可派发任务" /> : null}
          <div style={{ display: "grid", gap: 10 }}>
            {webhooks.map((w) => (
              <div key={w.id} style={{ ...CARD, padding: 12 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6 }}>
                  <Badge tone={w.done ? "default" : w.enabled ? "ok" : "warn"}>
                    {w.done ? "已完成" : w.enabled ? "启用" : "停用"}
                  </Badge>
                  <span style={{ marginLeft: "auto", fontSize: 11, color: "var(--color-ink-tertiary)", fontFamily: "monospace" }}>{shortId(w.id)}</span>
                </div>
                <div style={{ fontSize: 13, color: "var(--color-ink)", overflowWrap: "anywhere", marginBottom: 8 }}>{w.task}</div>
                <div style={{ display: "flex", alignItems: "center", gap: 12, fontSize: 11, color: "var(--color-ink-tertiary)" }}>
                  <span>触发 {w.trigger_count}{w.max_trigger != null ? `/${w.max_trigger}` : ""} 次</span>
                  <span>最近 {w.last_triggered ?? "—"}</span>
                  <button type="button" onClick={() => void toggleWebhook(w)} style={{ ...BTN, marginLeft: "auto" }}>
                    <Power size={12} aria-hidden /> {w.enabled ? "停用" : "启用"}
                  </button>
                  <button type="button" onClick={() => void removeWebhook(w)} style={BTN} aria-label="删除 Webhook">
                    <Trash2 size={12} aria-hidden />
                  </button>
                </div>
              </div>
            ))}
          </div>
        </>
      )}
    </div>
  );
}
