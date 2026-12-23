// ui/omb/src/xlb/xlb-skin-picker.test.tsx
/**
 * 2026-10-27 loop 批 4：SkinPickerPanel 行为守卫。
 * ① 遮罩 dismiss 回归（透明拦截层 fixed inset-0 z-40, 点外面即收; 历史遗留项"遮罩拦合成点击"
 *    经真鼠标实证为主观误判, 此测试锁死真实行为: 点击遮罩 = 面板摘除）;
 * ② Esc 关闭（批 4 新增: 对齐 xlb-apps-panel/xlb-command-palette 的 dialog 惯例; OMB 原版
 *    SkinPicker 无 Esc, 壳自持开关补上; 面板关闭时不挂监听, 不误伤聊天框 Esc 清输入）。
 */
import { createElement } from "react";
import { describe, expect, it, afterEach } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";
import { SkinPickerPanel } from "./SkinPickerPanel";

function src(): string {
  let p: string;
  try {
    p = fileURLToPath(new URL("./SkinPickerPanel.tsx", import.meta.url));
  } catch {
    p = resolve(process.cwd(), "src/xlb/SkinPickerPanel.tsx");
  }
  return readFileSync(p, "utf8");
}

const TOGGLE = 'button[title="切换皮肤（9 套）"]';

function open(container: HTMLElement) {
  act(() => {
    (container.querySelector(TOGGLE) as HTMLElement).click();
  });
}

describe("SkinPickerPanel 行为（2026-10-27 loop 批 4）", () => {
  let root: Root;
  let container: HTMLElement;
  afterEach(() => {
    if (root) act(() => root.unmount());
    if (container) container.remove();
  });

  function setup() {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    act(() => {
      root.render(createElement(SkinPickerPanel));
    });
  }

  it("点遮罩（fixed inset-0 z-40 拦截层）摘除面板", () => {
    setup();
    open(container);
    expect(container.querySelector(TOGGLE)!.getAttribute("aria-expanded")).toBe("true");
    const skinButtons = container.querySelectorAll("button[aria-pressed]");
    expect(skinButtons.length).toBeGreaterThan(0);
    act(() => {
      (container.querySelector("div.fixed.inset-0.z-40") as HTMLElement).click();
    });
    expect(container.querySelector(TOGGLE)!.getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelectorAll("button[aria-pressed]").length).toBe(0);
  });

  it("面板开时按 Esc 关闭（批 4 新增, 对齐壳内 apps-panel / command-palette 惯例）", () => {
    setup();
    open(container);
    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    });
    expect(container.querySelector(TOGGLE)!.getAttribute("aria-expanded")).toBe("false");
  });

  it("面板关时 Esc 无副作用（不挂监听, 再点按钮可重新打开）", () => {
    setup();
    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    });
    expect(container.querySelector(TOGGLE)!.getAttribute("aria-expanded")).toBe("false");
    open(container);
    expect(container.querySelector(TOGGLE)!.getAttribute("aria-expanded")).toBe("true");
  });

  it("源码守卫: 遮罩层 + 关闭时 return 的全局 keydown 惯例", () => {
    const s = src();
    expect(s).toContain("fixed inset-0 z-40");
    expect(s).toContain("if (e.key === \"Escape\") setOpen(false);");
    expect(s).toContain("if (!open) return;");
    expect(s).toContain("window.removeEventListener(\"keydown\", onKey);");
  });
});
