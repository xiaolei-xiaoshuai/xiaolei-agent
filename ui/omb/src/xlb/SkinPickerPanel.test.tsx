// ui/omb/src/xlb/SkinPickerPanel.test.tsx
/**
 * SkinPickerPanel 守卫（任务#4 美学升级, 2026-10-25）：
 * 触发器显示当前皮名；开面板出 9 皮 swatch（防写死回 3 皮）；
 * 点 swatch 调 applySkin 并收起 + 触发器切名；点拦截层（外面）收起。
 * applySkin 打桩（不碰真实皮肤副作用）；渲染走 React 19 act + createRoot（零新 dev-dep）。
 */
import { describe, expect, it, vi, beforeEach } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { SkinPickerPanel } from "./SkinPickerPanel";
import * as skins from "@/lib/skins";

vi.mock("@/lib/skins", async (importOriginal) => {
  const real = await importOriginal<typeof skins>();
  return { ...real, applySkin: vi.fn() };
});

let root: Root;
let container: HTMLElement;

function render(): void {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root.render(<SkinPickerPanel />);
  });
}

function triggerName(): string {
  const btn = [...container.querySelectorAll("button")].find((b) => b.getAttribute("aria-expanded") != null);
  return btn?.textContent ?? "";
}

beforeEach(() => {
  vi.mocked(skins.applySkin).mockClear();
  delete document.documentElement.dataset.skin;
  window.localStorage?.removeItem("omb-skin");
  document.body.innerHTML = "";
});

describe("SkinPickerPanel", () => {
  it("触发器显示当前皮名（readSkin 缺省 meadow）；面板收起时无 swatch", () => {
    render();
    expect(triggerName()).toContain("Meadow");
    expect(container.querySelectorAll("button[aria-pressed]").length).toBe(0);
  });

  it("点开出 10 皮 swatch（SKINS 全集，防被硬编码回 3 皮版）", () => {
    render();
    act(() => {
      const trigger = [...container.querySelectorAll("button")].find((b) => b.getAttribute("aria-expanded") != null);
      trigger!.click();
    });
    const swatches = container.querySelectorAll("button[aria-pressed]");
    expect(swatches).toHaveLength(10);
    expect([...swatches].map((b) => b.textContent).some((t) => t?.includes("Foundry"))).toBe(true);
  });

  it("点 swatch → applySkin(该皮) + 面板收起 + 触发器切名", () => {
    render();
    act(() => {
      const trigger = [...container.querySelectorAll("button")].find((b) => b.getAttribute("aria-expanded") != null);
      trigger!.click();
    });
    act(() => {
      const foundry = [...container.querySelectorAll<HTMLButtonElement>("button[aria-pressed]")].find((b) => b.textContent?.includes("Foundry"));
      foundry!.click();
    });
    expect(skins.applySkin).toHaveBeenCalledWith("foundry");
    expect(container.querySelectorAll("button[aria-pressed]").length).toBe(0);
    expect(triggerName()).toContain("Foundry");
  });

  it("点拦截层（点外面）收起面板", () => {
    render();
    act(() => {
      const trigger = [...container.querySelectorAll("button")].find((b) => b.getAttribute("aria-expanded") != null);
      trigger!.click();
    });
    const overlay = container.querySelector<HTMLElement>(".fixed.inset-0.z-40");
    expect(overlay).toBeTruthy();
    act(() => {
      overlay!.click();
    });
    expect(container.querySelector(".fixed.inset-0.z-40")).toBeNull();
    // swatch 全收
    expect(container.querySelectorAll("button[aria-pressed]").length).toBe(0);
  });
});
