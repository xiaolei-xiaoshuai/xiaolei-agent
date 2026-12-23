import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ApprovalCard, upsertApproval, type XlbApprovalReq } from "./ApprovalCard";

/**
 * ApprovalCard (M1 审批链路 UI 侧) 静态渲染 + upsert 去重守卫。
 * 后端 approval 事件形状 = XlbSseEventFuture { id, tool, args_digest, risk_digest }；
 * 本文件守「卡片结构 + 摘要回退 + 同 id 重放不产生第二张卡」。
 */
const req: XlbApprovalReq = {
  id: "tc-1",
  tool: "execute_shell",
  args_digest: "rm -rf /tmp/xlb",
  risk_digest: "危险: 递归删除",
};

describe("ApprovalCard", () => {
  it("渲染工具名 + 风险摘要 + 允许/拒绝按钮", () => {
    const html = renderToStaticMarkup(createElement(ApprovalCard, { req, onDecide: () => {} }));
    expect(html).toContain("execute_shell");
    expect(html).toContain("危险: 递归删除");
    expect(html).toContain("允许");
    expect(html).toContain("拒绝");
  });

  it("无风险摘要时回退参数摘要", () => {
    const html = renderToStaticMarkup(
      createElement(ApprovalCard, { req: { ...req, risk_digest: "" }, onDecide: () => {} }),
    );
    expect(html).toContain("rm -rf /tmp/xlb");
    expect(html).not.toContain("危险: 递归删除");
  });

  it("upsertApproval 按 id 去重", () => {
    const cur = upsertApproval([], req);
    expect(cur).toHaveLength(1);
    // 同 id 重放事件：不产生第二张卡
    expect(upsertApproval(cur, req)).toHaveLength(1);
    // 不同 id：追加
    expect(upsertApproval(cur, { ...req, id: "tc-2", tool: "write_file" })).toHaveLength(2);
  });

  // ── 2026-10-26 批 2 视觉升级守卫（approval-visual 常量 + OMB 动画类） ──
  it("pending 卡挂 OMB animate-panel-in 入场 + data-approval-row 标记", () => {
    const html = renderToStaticMarkup(createElement(ApprovalCard, { req, onDecide: () => {} }));
    expect(html).toContain('class="animate-panel-in"');
    expect(html).toContain('data-approval-row="pending"');
  });

  it("风险分级：risk_digest 含「危险」→ 高危徽标 + danger 描边; 普通摘要走 accent 40%", () => {
    const high = renderToStaticMarkup(createElement(ApprovalCard, { req, onDecide: () => {} }));
    expect(high).toContain("高危");
    expect(high).toContain("var(--color-danger) 50%");
    const low = renderToStaticMarkup(
      createElement(ApprovalCard, { req: { ...req, risk_digest: "仅读操作" }, onDecide: () => {} }),
    );
    expect(low).not.toContain("高危");
    expect(low).toContain("var(--color-accent) 40%");
  });

  it("resolved → settled 单行降级（按钮收起 + ✅/❌ 结果 + hairline/30 描边）", () => {
    const allowed = renderToStaticMarkup(
      createElement(ApprovalCard, { req, onDecide: () => {}, resolved: "allow" }),
    );
    expect(allowed).toContain('data-approval-row="settled"');
    expect(allowed).toContain("已允许");
    expect(allowed).not.toContain(">允许</button>");
    const denied = renderToStaticMarkup(
      createElement(ApprovalCard, { req, onDecide: () => {}, resolved: "deny" }),
    );
    expect(denied).toContain("已拒绝");
    expect(denied).toContain("var(--color-danger)");
    expect(denied).toContain("var(--color-hairline) 30%");
  });
});
