// ui/omb/src/xlb/xlb-onboarding.test.tsx
/**
 * 2026-10-26 批 5: 8 视图引导守卫（推进/跳过/完成持久化/断点恢复, 真 localStorage + 假 DOM 锚点）。
 * 2026-10-28 loop 批 15 迁移（批次注明）: 步骤 9 → 3（面板组撤除收进 ＋ 菜单）,
 * 锚点 xlb-rail-* 全作废 → xlb-bot-row / xlb-plus-menu; 进度串 1/9 → 1/3 等随之迁移;
 * ProgressDots 例改 total=3（纯组件守卫, 总数随意, 断言指针 + N 点槽 = N+1 子节点）。
 */
import { createElement } from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import { ONBOARDING_LS_KEY, XLB_TOUR_STEPS, XlbOnboarding, XlbProgressDots } from "./xlb-onboarding";

// happy-dom 环境无全局 localStorage（jsdom 才有）→ 内存兜底, 行为与真 localStorage 一致
if (typeof globalThis.localStorage === "undefined") {
  const store = new Map<string, string>();
  (globalThis as Record<string, unknown>).localStorage = {
    getItem: (k: string) => (store.has(k) ? store.get(k) : null),
    setItem: (k: string, v: string) => {
      store.set(k, String(v));
    },
    removeItem: (k: string) => {
      store.delete(k);
    },
    clear: () => store.clear(),
    key: (i: number) => [...store.keys()][i] ?? null,
    get length() {
      return store.size;
    },
  };
}

let root: Root | null = null;
let container: HTMLDivElement | null = null;

function cleanupAnchors(): void {
  document.querySelectorAll("[data-tour]").forEach((el) => el.remove());
}

async function mount(initial: string | null): Promise<void> {
  if (initial === null) localStorage.removeItem(ONBOARDING_LS_KEY);
  else localStorage.setItem(ONBOARDING_LS_KEY, initial);
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(createElement(XlbOnboarding));
  });
}

function buttonByLabel(label: string): HTMLButtonElement | undefined {
  return Array.from(document.body.querySelectorAll("button")).find(
    (b) => (b.textContent ?? "").includes(label),
  ) as HTMLButtonElement | undefined;
}

function ensureAnchor(name: string): void {
  if (document.querySelector(`[data-tour="${name}"]`)) return;
  const el = document.createElement("button");
  el.setAttribute("data-tour", name);
  el.textContent = name;
  // jsdom 全 0 矩形 → measure 视为不可见; 给非零 rect + 非空 client rects
  el.getBoundingClientRect = () =>
    ({ left: 10, top: 50, right: 44, bottom: 84, width: 34, height: 34, x: 10, y: 50 } as DOMRect);
  el.getClientRects = () => [{}] as unknown as ReturnType<HTMLElement["getClientRects"]>;
  document.body.appendChild(el);
}

afterEach(async () => {
  await act(async () => root?.unmount());
  root = null;
  container?.remove();
  container = null;
  localStorage.removeItem(ONBOARDING_LS_KEY);
  cleanupAnchors();
});

describe("XlbOnboarding 步骤状态机", () => {
  it("首次（无 key）：welcome 居中大卡 + 进度 1/3（批 15 迁移: 旧 1/9 作废, 步骤 9 → 3）", async () => {
    await mount(null);
    expect(document.body.textContent).toContain("欢迎");
    expect(document.body.textContent).toContain("1/3");
    expect(localStorage.getItem(ONBOARDING_LS_KEY)).toBeNull();
  });

  it("「下一步」推进：断点写 '1' + spotlight 卡出锚点步骤（小雷 bot 行, 批 15 迁移: 旧 xlb-rail-chat 作废）", async () => {
    await mount(null);
    ensureAnchor("xlb-bot-row");
    await act(async () => {
      buttonByLabel("下一步")?.click();
    });
    expect(localStorage.getItem(ONBOARDING_LS_KEY)).toBe("1");
    expect(document.body.textContent).toContain("小雷（机器人）");
    expect(document.body.textContent).toContain("2/3");
  });

  it("「跳过」→ 'done' 持久化 → 再挂载永不再现", async () => {
    await mount(null);
    await act(async () => {
      buttonByLabel("跳过")?.click();
    });
    expect(localStorage.getItem(ONBOARDING_LS_KEY)).toBe("done");
    expect(document.body.textContent).not.toContain("欢迎");
    // 再挂载一次仍静默
    await mount("done");
    expect(document.body.querySelector("[role=dialog]")).toBeNull();
  });

  it("断点恢复：预置 '2'（0-based 步序）→ 直接出 ＋ 菜单步, 进度 3/3（批 15 迁移: 旧 '5'→mcp 步作废, 锚点 xlb-rail-mcp → xlb-plus-menu）", async () => {
    ensureAnchor("xlb-plus-menu");
    await mount("2");
    expect(document.body.textContent).toContain("＋ 菜单（视图入口）");
    expect(document.body.textContent).toContain("3/3");
  });

  it("末步按钮文案为「完成」, 点击后 done", async () => {
    for (const s of XLB_TOUR_STEPS) if (s.anchor) ensureAnchor(s.anchor);
    await mount(String(XLB_TOUR_STEPS.length - 1));
    await act(async () => {
      buttonByLabel("完成")?.click();
    });
    expect(localStorage.getItem(ONBOARDING_LS_KEY)).toBe("done");
  });

  it("XlbProgressDots 按 total 渲染点槽（批 15 迁移: total 3 → 指针 + 3 点 = 4 子节点; 旧 8 视图 9 子节点作废）", async () => {
    const c2 = document.createElement("div");
    document.body.appendChild(c2);
    const r2 = createRoot(c2);
    // React 19 createRoot().render 是异步的 → act 冲刷后再断言, 否则 firstChild 还是 null
    await act(async () => {
      r2.render(createElement(XlbProgressDots, { total: 3, index: 1 }));
    });
    const rootDiv = c2.firstChild as HTMLDivElement;
    expect(rootDiv.children.length).toBe(4); // accent 指针 + 3 个点槽
    await act(async () => r2.unmount());
    c2.remove();
  });
});
