// ui/omb/src/xlb/xlb-new-session-auto-approve.test.ts
/**
 * 回归守卫（2026-12-02）：网页端新建会话默认走真核（auto_approve=true）。
 *
 * 背景：Phase 1 让 computer_ 与 browser_ 自动化工具进入 V2 工具表，但网页端
 * 新会话默认 auto_approve=false → 走轻引擎（web_app/tools.py 只有文件/shell
 * 工具），模型看不到自动化工具。实测：同一任务轻引擎答"没有此工具"，真核
 * 成功调用 computer_get_screen_size。故把两处建会话改为 true。
 *
 * 锁：XlbShell.tsx 两处 createSession 都传 auto_approve: true（无遗留 false）。
 */
import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

function src(rel: string): string {
  return readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");
}

const shell = src("./XlbShell.tsx");

describe("网页端新会话默认真核（自动化工具可见）", () => {
  it("XlbShell 两处 createSession 都传 auto_approve: true，无遗留 false", () => {
    const trues = (shell.match(/createSession\(\{\s*auto_approve:\s*true/g) || []).length;
    const falses = (shell.match(/createSession\(\{\s*auto_approve:\s*false/g) || []).length;
    expect(trues >= 2).toBe(true); // 至少两处建会话应显式 true
    expect(falses === 0).toBe(true); // 不应再有 createSession({auto_approve:false})
  });
});
