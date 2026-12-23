// ui/omb/src/xlb/xlb-model-chip.test.tsx
/**
 * 2026-10-27 loop 批 5：顶栏 OMB 化 —— 身份 pill + 模型 chip（5199 主列 chathead 语义）。
 * ① 行为: 钮皮展开 / provider 行点击 onCommit(default_model) / 自由输入 Enter 提交 / Esc 关 /
 *    locked（busy 或无会话）不展开（OMB ModelPicker L771 `if (bot.busy) return;` 同款）;
 * ② 源码守卫: OMB ModelPicker.tsx L788-816 皮串 + `max-w-[160px] truncate` 在位;
 * ③ 壳顶栏守卫: 三栏 grid `minmax(0,1fr) auto minmax(0,1fr)` + 身份 pill 皮串 + XlbMaus 头像
 *    + XlbModelChip 接线（数据走 patchActive({model}), 组件不碰 api）。
 */
import { createElement } from "react";
import { describe, expect, it, vi, afterEach } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";
import { XlbModelChip } from "./xlb-model-chip";
import type { XlbProviderRow } from "./xlb-api";

function src(rel: string): string {
  let p: string;
  try {
    p = fileURLToPath(new URL(rel, import.meta.url));
  } catch {
    p = resolve(process.cwd(), "src/xlb", rel);
  }
  return readFileSync(p, "utf8");
}

function prov(over: Partial<XlbProviderRow>): XlbProviderRow {
  return {
    name: "p",
    display_name: "",
    available: false,
    default_model: "",
    model_keyword: "",
    auth_type: "",
    supports_vision: false,
    force_non_stream: false,
    model_passthrough: false,
    ...over,
  };
}

const AGNES = prov({ name: "agnes", display_name: "Agnes", available: true, default_model: "agnes-3.0-flash", model_keyword: "agnes" });
const OPENAI = prov({ name: "openai", display_name: "OpenAI", available: true, default_model: "gpt-x", model_keyword: "openai" });
const DEAD = prov({ name: "dead", display_name: "无凭据方", available: false, default_model: "x-1" });

const BTN = 'button[aria-haspopup="dialog"]';

function setup(props: Partial<Parameters<typeof XlbModelChip>[0]>) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const onCommit = vi.fn();
  act(() => {
    root.render(
      createElement(XlbModelChip, {
        model: "agnes-3.0-flash",
        providers: [AGNES, OPENAI, DEAD],
        busy: false,
        hasSession: true,
        onCommit,
        ...props,
      }),
    );
  });
  return { container, root, onCommit };
}

describe("XlbModelChip 行为（2026-10-27 loop 批 5, 顶栏 OMB 模型 chip）", () => {
  let lastRoot: Root | undefined;
  let lastContainer: HTMLElement | undefined;
  afterEach(() => {
    const r = lastRoot;
    const c = lastContainer;
    if (r) act(() => r.unmount());
    lastRoot = undefined;
    if (c) {
      c.remove();
      lastContainer = undefined;
    }
  });

  it("默认收起; 点开 → 拦截层 + 玻璃面板（自由输入行 + 仅可用 provider 行）", () => {
    const s = setup({});
    lastRoot = s.root;
    lastContainer = s.container;
    expect(s.container.querySelector(BTN)).not.toBeNull();
    expect(s.container.querySelector(BTN)!.getAttribute("aria-expanded")).toBe("false");
    act(() => {
      (s.container.querySelector(BTN) as HTMLElement).click();
    });
    expect(s.container.querySelector(BTN)!.getAttribute("aria-expanded")).toBe("true");
    // 壳轻拦截层惯例（SkinPicker 同款）
    expect(s.container.querySelector("div.fixed.inset-0.z-40")).not.toBeNull();
    // 玻璃面板 + 自由输入行（旧顶栏 PILL 功能迁入）
    expect(s.container.querySelector(".glass-surface")).not.toBeNull();
    const input = s.container.querySelector("input")!;
    expect(input.className).toContain("xlb-pill-input");
    // 可用行 = 2（DEAD available:false 不列）
    expect(s.container.querySelectorAll("button[title^='切换到']")).toHaveLength(2);
    // 当前值行打勾（Agnes 默认模型 = model）
    expect(s.container.querySelectorAll("svg").length).toBeGreaterThan(0);
  });

  it("点 provider 行 → onCommit(default_model) + 面板收起", () => {
    const s = setup({ model: "" });
    lastRoot = s.root;
    lastContainer = s.container;
    act(() => {
      (s.container.querySelector(BTN) as HTMLElement).click();
    });
    const rows = Array.from(s.container.querySelectorAll("button[title^='切换到']")) as HTMLElement[];
    act(() => {
      rows[0].click();
    });
    expect(s.onCommit).toHaveBeenCalledTimes(1);
    expect(s.onCommit).toHaveBeenCalledWith(AGNES.default_model);
    expect(s.container.querySelector(BTN)!.getAttribute("aria-expanded")).toBe("false");
  });

  it("自由输入行: 草稿 = 当前值时 Enter 不触发 onCommit（只关面板）", () => {
    const s = setup({ model: "agnes-3.0-flash" });
    lastRoot = s.root;
    lastContainer = s.container;
    act(() => {
      (s.container.querySelector(BTN) as HTMLElement).click();
    });
    const input = s.container.querySelector("input")!;
    act(() => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(s.onCommit).not.toHaveBeenCalled();
    expect(s.container.querySelector(BTN)!.getAttribute("aria-expanded")).toBe("false");
  });

  it("自由输入行: 改草稿 + Enter → onCommit(草稿)", () => {
    const s = setup({ model: "agnes-3.0-flash" });
    lastRoot = s.root;
    lastContainer = s.container;
    act(() => {
      (s.container.querySelector(BTN) as HTMLElement).click();
    });
    const input = s.container.querySelector("input")! as HTMLInputElement;
    // 改草稿（React value tracking: 走原型 setter + input 事件）
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")!.set!;
    act(() => {
      setter.call(input, "gpt-x");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    act(() => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(s.onCommit).toHaveBeenCalledTimes(1);
    expect(s.onCommit).toHaveBeenCalledWith("gpt-x");
  });

  it("面板开时 Esc 关闭（壳内 dialog 惯例, 关时不挂监听）", () => {
    const s = setup({});
    lastRoot = s.root;
    lastContainer = s.container;
    act(() => {
      (s.container.querySelector(BTN) as HTMLElement).click();
    });
    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    });
    expect(s.container.querySelector(BTN)!.getAttribute("aria-expanded")).toBe("false");
  });

  it("locked: busy=true 或 无会话 → 点不开, title 走对应文案（OMB L771 busy 锁同款）", () => {
    const busy = setup({ busy: true });
    lastRoot = busy.root;
    lastContainer = busy.container;
    act(() => {
      (busy.container.querySelector(BTN) as HTMLElement).click();
    });
    expect(busy.container.querySelector(BTN)!.getAttribute("aria-expanded")).toBe("false");
    expect(busy.container.querySelector(BTN)!.getAttribute("title")).toBe("运行中不可切换模型");
    lastRoot!.unmount();
    lastRoot = undefined;
    lastContainer!.remove();
    lastContainer = undefined;

    const idle = setup({ hasSession: false });
    lastRoot = idle.root;
    lastContainer = idle.container;
    act(() => {
      (idle.container.querySelector(BTN) as HTMLElement).click();
    });
    expect(idle.container.querySelector(BTN)!.getAttribute("aria-expanded")).toBe("false");
    expect(idle.container.querySelector(BTN)!.getAttribute("title")).toBe("先打开会话再切换模型");
  });
});

describe("XlbModelChip + 壳顶栏 OMB 皮（源码守卫）", () => {
  it("chip 源码: OMB ModelPicker L788-816 皮串 + busy 锁语义在位", () => {
    const chip = src("./xlb-model-chip.tsx");
    expect(chip).toContain("rounded-full border border-hairline/40 bg-control/60 py-1 pl-2 pr-2.5");
    expect(chip).toContain("max-w-[160px] truncate");
    expect(chip).toContain("if (locked) return;"); // OMB `if (bot.busy) return;` 同款
    expect(chip).toContain("rotate-180");
    // 壳轻拦截层惯例（同 SkinPicker/apps-panel）
    expect(chip).toContain("fixed inset-0 z-40");
  });

  it("壳顶栏: 三栏 grid + 身份 pill 皮 + bot 头像 + XlbModelChip 接线 patchActive（批 16 迁移: pill 头像 XlbMaus 22 → XlbBotAvatar 22（跟 active 会话归属 bot 走; 内置小雷仍渲染星舰））", () => {
    const shell = src("./XlbShell.tsx");
    expect(shell).toContain('gridTemplateColumns: "minmax(0,1fr) auto minmax(0,1fr)"');
    // 2026-10-28 批 14 迁移: pill 身份段（头像+名）变 data-xlb-bot-pill 按钮, pl-1.5 随迁进按钮,
    // pill 皮串去 pl-1.5（旧串 "py-0.5 pl-1.5 pr-1" 作废）
    expect(shell).toContain("rounded-full border border-hairline/40 bg-control/60 py-0.5 pr-1");
    expect(shell).toContain("py-0.5 pl-1.5 pr-1 text-ink transition-colors hover:bg-raised/50");
    expect(shell).toContain('<XlbBotAvatar profile={activeOwnerBot} size={22}');
    expect(shell).toContain('<XlbModelChip');
    // 2026-12-10 迁移（语义换防）: 旧一行式 `onCommit={(m) => void patchActive({ model: m })}` 已撤 ——
    // 2026-12-06 P0 模型选择统一入口（~/.xiaolei/model_selection.json + app_config, 与 CLI /model 同口径）
    // 后 onCommit 为多行块: setXlbModelSelection 全局 + patchActive 会话级覆盖。意图（chip 接线 patchActive model）保留。
    expect(shell).toContain("void patchActive({ model: m || \"default\" });");
    expect(shell).toContain("void api.setXlbModelSelection(m || \"default\")");
    // 旧顶栏裸 PILL input 已撤（自由输入行迁入 chip）
    expect(shell).not.toContain("onBlur={commitModel}");
  });
});
