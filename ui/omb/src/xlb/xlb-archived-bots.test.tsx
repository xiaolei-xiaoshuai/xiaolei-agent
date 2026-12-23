// ui/omb/src/xlb/xlb-archived-bots.test.tsx
/**
 * 2026-11-25/26: 已归档机器人「侧栏行」守卫（「删除不丢数据」恢复面）。
 * 2026-11-25 晚入口演变：modal Dialog → 侧栏常驻可折叠区 + XlbArchivedBotRow 行，
 * 本守卫同步改为直接测行组件（原 Dialog 用例随实现退役）。
 * - 行 = 色点 + 名称 + 归档于 + 恢复钮（回调触发）
 * - 彻底删除两步 arming: 第一次只 arm, 3s 超时解除; 第二次才回调
 * - 壳接线守卫：侧栏区 + XlbArchivedBotRow 挂接
 * 数据层 round-trip 守卫在 xlb-bot-profiles.test.tsx。
 */
import { createElement } from "react";
import { act } from "react";
import { readFileSync } from "node:fs";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { XlbArchivedBotRow } from "./xlb-archived-bots";
import { createBotProfile, type ArchivedBotEntry } from "./xlb-bot-profiles";

function entry(name: string, botId?: string): ArchivedBotEntry {
  const p = createBotProfile({ name, hue: 210 });
  if (botId) p.id = botId;
  return { profile: p, archivedAt: 1_761_000_000 };
}

let root: Root | null = null;
let container: HTMLDivElement | null = null;

function mountRow(props: {
  e: ArchivedBotEntry;
  onRestore?: () => void;
  onRemove?: () => void;
}): void {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  root.render(
    createElement(XlbArchivedBotRow, {
      entry: props.e,
      onRestore: () => props.onRestore?.(),
      onRemove: () => props.onRemove?.(),
    }),
  );
}

afterEach(async () => {
  await act(async () => root?.unmount());
  root = null;
  container?.remove();
  vi.useRealTimers();
});

describe("XlbArchivedBotRow（归档 bot 侧栏恢复面）", () => {
  it("行渲染（名称 + 归档于 + 恢复钮）; 点恢复 → onRestore", async () => {
    let restored = 0;
    await act(async () => mountRow({ e: entry("小美", "bot_zha"), onRestore: () => restored++ }));
    const row = document.querySelector("[data-xlb-archived-bot-row]");
    expect(row?.getAttribute("data-xlb-archived-bot-row")).toBe("bot_zha");
    expect(row?.textContent).toContain("小美");
    expect(row?.textContent).toContain("归档于");
    const restore = document.querySelector("[data-xlb-archived-restore]") as HTMLButtonElement;
    expect(restore).not.toBeNull();
    await act(async () => restore.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(restored).toBe(1);
  });

  it("彻底删除两步 arming: 第一次只 arm 不回调, 3s 超时解除; 第二次才回调", async () => {
    vi.useFakeTimers();
    let removed = 0;
    await act(async () => mountRow({ e: entry("小美", "bot_zha"), onRemove: () => removed++ }));
    const btn = document.querySelector("[data-xlb-archived-remove]") as HTMLButtonElement;
    await act(async () => btn.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(removed).toBe(0);
    expect(btn.textContent).toContain("再点确认删除");
    await act(async () => btn.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(removed).toBe(1);
    // 再 arm 一次 → 超时自动解除
    await act(async () => btn.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(removed).toBe(1);
    expect(btn.textContent).toContain("再点确认删除");
    await act(async () => { vi.advanceTimersByTime(3000); });
    expect(btn.textContent).toContain("彻底删除");
    await act(async () => btn.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(removed).toBe(1); // 解除后再点 = 重新 arm
    vi.useRealTimers();
  });
});

describe("XlbShell 归档区接线（源文件守卫）", () => {
  it("侧栏「已归档机器人 (N)」区挂 XlbArchivedBotRow", () => {
    const src = readFileSync("src/xlb/XlbShell.tsx", "utf-8");
    expect(src).toContain("XlbArchivedBotRow");
    expect(src).toContain("已归档机器人 (");
    expect(src).not.toContain("XlbArchivedBotsDialog");
  });
});
