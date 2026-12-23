/**
 * ApprovalCard — M1 审批卡：后端发 { type: "approval" } SSE 事件时挂起一个工具调用，
 * 卡片显示工具名 + 参数/风险摘要，allow/deny 决定 POST /api/sessions/{sid}/approve。
 *
 * 事件形状对齐 XlbSseEventFuture（ui/xiaolei-protocol/protocol.ts）：
 *   { type: "approval"; id: string; tool: string; args_digest: string; risk_digest: string }
 *
 * 样式只用 OMB 设计 token（styles.css 皮肤体系），不引第三方组件。
 * 2026-10-26 批 2 视觉升级：pending accent 描边 + animate-panel-in 入场 +
 * 风险分级（approval-visual 常量）；新增可选 resolved 态 = settled 单行降级
 * （hairline/30 + opacity .7, 按钮收起, 显示 ✅/❌ 结果行）。逻辑（onDecide
 * → POST /approve）不动。
 */
import {
  approvalCardBorder,
  approvalRiskTier,
  APPROVAL_SETTLED_BORDER,
  APPROVAL_SETTLED_OPACITY,
  APPROVAL_WARN_BG,
  APPROVAL_WARN_BORDER,
} from "./approval-visual";
export interface XlbApprovalReq {
  id: string; // tool_call_id
  tool: string;
  args_digest: string;
  risk_digest: string;
}

/** 追加一个待审批（按 id 去重：同一次工具调用重放事件不产生第二张卡）。 */
export function upsertApproval(cur: XlbApprovalReq[], req: XlbApprovalReq): XlbApprovalReq[] {
  if (cur.some((x) => x.id === req.id)) return cur;
  return [...cur, req];
}

export function ApprovalCard({
  req,
  onDecide,
  resolved,
}: {
  req: XlbApprovalReq;
  onDecide: (id: string, decision: "allow" | "deny") => void;
  /** 2026-10-26 settled 降级：壳在 decide 后可传已决结果, 卡收成单行（按钮收起） */
  resolved?: "allow" | "deny";
}) {
  const summary = req.risk_digest || req.args_digest || "（无摘要）";
  const tier = approvalRiskTier(req.risk_digest);
  const settled = resolved !== undefined;

  if (settled) {
    // OMB settled 单行：hairline/30 描边 + opacity .7 + 结果行（✅/❌, success/danger token）
    return (
      <div
        data-approval-row="settled"
        style={{
          background: "var(--color-card)",
          border: `1px solid ${APPROVAL_SETTLED_BORDER}`,
          borderRadius: 10,
          padding: "6px 12px",
          marginBottom: 8,
          fontSize: 13,
          color: "var(--color-ink-secondary)",
          opacity: APPROVAL_SETTLED_OPACITY,
        }}
      >
        {resolved === "allow" ? "✅" : "❌"}{" "}
        <b style={{ color: "var(--color-ink)" }}>{req.tool}</b> · {summary}{" "}
        <span style={{ color: resolved === "allow" ? "var(--color-success)" : "var(--color-danger)", fontWeight: 600 }}>
          {resolved === "allow" ? "已允许" : "已拒绝"}
        </span>
      </div>
    );
  }

  return (
    <div
      data-approval-row="pending"
      className="animate-panel-in"
      style={{
        background: "var(--color-card)",
        border: `1px solid ${approvalCardBorder(tier)}`,
        borderRadius: 10,
        padding: "10px 12px",
        marginBottom: 8,
        fontSize: 13,
        color: "var(--color-ink)",
      }}
    >
      <div style={{ fontWeight: 600, display: "flex", alignItems: "center", gap: 6 }}>
        <span aria-hidden="true" style={{ color: tier === "high" ? "var(--color-danger)" : "var(--color-accent)" }}>🛡</span>
        工具审批：{req.tool}
        {tier === "high" && (
          <span
            style={{
              fontSize: 11,
              color: "var(--color-danger)",
              border: `1px solid ${APPROVAL_WARN_BORDER}`,
              borderRadius: 999,
              padding: "0 8px",
            }}
          >
            高危
          </span>
        )}
      </div>
      {/* OMB 告警盒语义: warning 30% 边 + 10% 底（color-mix 渲染期解析, 9 皮零改动） */}
      <div
        style={{
          marginTop: 6,
          border: `1px solid ${APPROVAL_WARN_BORDER}`,
          background: APPROVAL_WARN_BG,
          borderRadius: 8,
          padding: "4px 8px",
          color: "var(--color-ink-secondary)",
          fontFamily: "ui-monospace, monospace",
          fontSize: 12,
          whiteSpace: "pre-wrap",
        }}
      >
        {summary}
      </div>
      <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
        <button
          onClick={() => onDecide(req.id, "allow")}
          style={{
            border: "none",
            background: "var(--color-accent)",
            color: "var(--color-accent-ink)",
            borderRadius: 8,
            padding: "5px 14px",
            fontSize: 12,
            fontWeight: 600,
            cursor: "pointer",
          }}
        >
          允许
        </button>
        <button
          onClick={() => onDecide(req.id, "deny")}
          style={{
            border: "1px solid var(--color-danger)",
            background: "transparent",
            color: "var(--color-danger)",
            borderRadius: 8,
            padding: "5px 14px",
            fontSize: 12,
            fontWeight: 600,
            cursor: "pointer",
          }}
        >
          拒绝
        </button>
      </div>
    </div>
  );
}
