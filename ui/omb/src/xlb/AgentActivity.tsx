/**
 * AgentActivity — M1.7 活动抽屉（设计稿 §3「看着它干活」：每条在飞后台子代理一行）。
 *
 * 数据 = GET /api/sessions/{sid}/agents（session_adapter 薄路由）= spawn.list_agents
 * 的 live mailbox ∩ 父子登记，mailbox_digest 走 peek()（非破坏性）。
 * 信任模式下 task/orchestrate 派出的后台子代理可见；严格模式轻引擎不派子代理 → 恒空。
 * 渲染：task_id（缩写）· phase · 信箱深度 · digest（单行省略, title 全文）。
 * 样式只用 OMB 设计 token（styles.css 皮肤体系）。
 */
import { useEffect, useReducer } from "react";
import type { XlbAgentRow } from "./xlb-api";
import { fmtMs } from "./ToolSteps";
import { WorkingDots } from "../components/WorkingIndicator";

/** 模块级 first_seen: task_id → 本页面生命周期内首次看到的时刻（epoch ms）。
 *  模块级（非组件 state）——活动抽屉关闭/重开不重置秒表；agent 完成消失即自然停显。 */
const FIRST_SEEN: Map<string, number> = new Map();

export function AgentActivity({ agents, loading }: { agents: XlbAgentRow[]; loading: boolean }) {
  const [, force] = useReducer((c: number) => c + 1, 0);

  // 首次见到某 agent 时记 first_seen；在飞期间 1s tick 刷新"在飞 Ns"读数
  useEffect(() => {
    const now = Date.now();
    let added = false;
    for (const a of agents) if (!FIRST_SEEN.has(a.task_id)) { FIRST_SEEN.set(a.task_id, now); added = true; }
    // first_seen 是模块级 Map, 渲染时不可见 → 新记录立即 force() 重渲, "在飞 0ms" 不用等第一个 1s tick
    if (added) force();
  }, [agents]);
  useEffect(() => {
    if (agents.length === 0) return;
    const id = setInterval(() => force(), 1000);
    return () => clearInterval(id);
  }, [agents.length]);

  return (
    <div
      style={{
        background: "var(--color-panel)",
        borderBottom: "1px solid var(--color-hairline)",
        padding: "8px 14px",
        fontSize: 12,
        color: "var(--color-ink-secondary)",
      }}
      aria-label="子代理活动"
    >
      <div style={{ fontWeight: 600, color: "var(--color-ink)", marginBottom: 6 }}>
        子代理活动{agents.length > 0 ? `（${agents.length} 在飞）` : ""}
      </div>
      {loading ? (
        <div style={{ color: "var(--color-ink-tertiary)" }}>加载中…</div>
      ) : agents.length === 0 ? (
        <div style={{ color: "var(--color-ink-tertiary)" }}>无在飞子代理（信任模式的后台 task/orchestrate 会显示在这里）</div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          {agents.map((a) => (
            <div
              key={a.task_id}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                border: "1px solid var(--color-hairline)",
                borderRadius: 8,
                padding: "5px 10px",
                background: "var(--color-inset)",
              }}
            >
              {/* 2026-10-26 批 2: 整行 = busy, 挂 OMB WorkingDots（三 dot status-pulse 呼吸,
                  styles.css L1460 keyframe + L1490 reduced-motion 静止兜底; bg-current 吃 accent） */}
              <span style={{ color: "var(--color-accent)" }}>
                <WorkingDots size={3} />
              </span>
              <span style={{ fontFamily: "ui-monospace, monospace", color: "var(--color-accent)" }}>
                {a.task_id.slice(0, 12)}
              </span>
              <span
                style={{
                  border: "1px solid var(--color-hairline)",
                  borderRadius: 999,
                  padding: "1px 7px",
                  fontSize: 11,
                  color: "var(--color-ink-secondary)",
                }}
              >
                {a.phase}
              </span>
              {typeof a.mailbox_depth === "number" && a.mailbox_depth > 0 && (
                <span title="信箱深度" style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>
                  信箱 {a.mailbox_depth}
                </span>
              )}
              {/* 2026-10-26 在飞秒表: 模块级 first_seen（抽屉重开不重置）→ 1s tick fmtMs 读数 */}
              {FIRST_SEEN.has(a.task_id) && (
                <span
                  data-testid="agent-elapsed"
                  title="本页面生命周期内该子代理已运行时长"
                  style={{ fontSize: 11, color: "var(--color-ink-tertiary)", fontVariantNumeric: "tabular-nums" }}
                >
                  在飞 {fmtMs(Math.max(0, Date.now() - FIRST_SEEN.get(a.task_id)!)) ?? "0ms"}
                </span>
              )}
              <span
                title={a.mailbox_digest || a.task || ""}
                style={{
                  flex: 1,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                  color: "var(--color-ink-secondary)",
                }}
              >
                {a.mailbox_digest || a.task || "（暂无信箱消息）"}
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
