// ui/omb/src/xlb/xlb-command-palette.test.tsx
/**
 * 2026-10-26 批 C: 全量 CLI 命令目录面板守卫（分组渲染 / 可执行性标注 / 复制 / ⌘K / Esc / 过滤）。
 *
 * 数据源 = api.listCommandCatalog()（GET /api/extensions/ui-commands-catalog, 单源 CLI）,
 * 本测试用假 api 注入 catalog, 锁:
 * 1. 全部分组渲染 + executable 行「在壳里执行」徽标 + REPL-only 行「→ CLI 端」徽标 + 复制钮;
 * 2. ⌘K 窗口键监听 → onOpenChange(true);
 * 3. 过滤框按 name/desc 匹配收窄行;
 * 4. Enter 执行可执行行 → api.sendChat(sid, "/name", true) + 关面板;
 * 5. REPL-only 复制钮 → clipboard.writeText("/name") + 行内「已复制」提示;
 * 6. Esc 关面板。
 */
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { XlbCommandCatalog } from "./xlb-api";
import { XlbCommandPalette } from "./xlb-command-palette";

const CATALOG: XlbCommandCatalog = {
  groups: [
    {
      title: "🧬 子代理",
      commands: [
        { name: "wf", desc: "JS 编排回放", executable: true },
        { name: "run", desc: "运行任务", executable: false },
      ],
    },
    {
      title: "🧭 导航",
      commands: [
        { name: "help", desc: "查看帮助", executable: true },
        { name: "recall", desc: "召回记忆", executable: false },
      ],
    },
  ],
  note: "",
};

let root: Root | null = null;
let container: HTMLDivElement | null = null;
let sendChat: ReturnType<typeof vi.fn>;
let onOpenChange: (open: boolean) => void;
let writeText: ReturnType<typeof vi.fn>;

function makeFakeApi() {
  return {
    listCommandCatalog: vi.fn().mockResolvedValue(CATALOG),
    sendChat,
  } as unknown as import("./xlb-api").XlbSessionApi;
}

async function mount(open: boolean): Promise<void> {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(
      createElement(XlbCommandPalette, {
        api: makeFakeApi(),
        activeSid: "s1",
        open,
        onOpenChange,
      }),
    );
  });
}

function dialog(): HTMLElement | null {
  return document.querySelector("[role=dialog]");
}

beforeEach(() => {
  sendChat = vi.fn().mockResolvedValue({ started: true, sid: "s1" });
  onOpenChange = vi.fn();
  writeText = vi.fn().mockResolvedValue(undefined);
  // happy-dom 无 navigator.clipboard → 注入 stub 锁成功路径（组件内有 textarea 兜底, 此处锁首选路径）
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
});

afterEach(async () => {
  await act(async () => root?.unmount());
  root = null;
  container?.remove();
  container = null;
});

describe("XlbCommandPalette", () => {
  it("渲染全部分组: executable 行「在壳里执行」, REPL-only 行「→ CLI 端」+ 复制钮", async () => {
    await mount(true);
    expect(dialog()).not.toBeNull();
    const text = document.body.textContent ?? "";
    expect(text).toContain("🧬 子代理");
    expect(text).toContain("🧭 导航");
    // 可执行行徽标 ×2（wf / help）
    expect(document.body.textContent?.split("在壳里执行").length - 1).toBe(2);
    // REPL-only 行徽标 + 复制按钮（aria-label 锁）
    expect(text.split("→ CLI 端").length - 1).toBe(2);
    expect(document.querySelector('button[aria-label="复制 /run"]')).not.toBeNull();
    expect(document.querySelector('button[aria-label="复制 /recall"]')).not.toBeNull();
    // 可执行行没有复制钮
    expect(document.querySelector('button[aria-label="复制 /wf"]')).toBeNull();
  });

  it("⌘K 窗口键监听: open=false 时按 meta+k → onOpenChange(true)", async () => {
    await mount(false);
    expect(dialog()).toBeNull();
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", metaKey: true }));
    });
    expect(onOpenChange).toHaveBeenCalledWith(true);
  });

  it("过滤框: 输入 recall 只剩 recall 行（name 前缀/包含 + desc 匹配）", async () => {
    await mount(true);
    const input = document.querySelector<HTMLInputElement>('input[aria-label="搜索命令"]')!;
    expect(input).not.toBeNull();
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")!.set!;
      setter.call(input, "recall");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("/recall");
    expect(text).not.toContain("/help");
    expect(text).not.toContain("/wf");
    expect(text).not.toContain("/run");
  });

  it("Enter 执行可执行行（游标 0 = 首行 wf）: sendChat(s1, '/wf', true) + 关面板", async () => {
    await mount(true);
    const input = document.querySelector<HTMLInputElement>('input[aria-label="搜索命令"]')!;
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(sendChat).toHaveBeenCalledWith("s1", "/wf", true);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("REPL-only 复制钮: clipboard.writeText('/run') + 行内「已复制」提示", async () => {
    await mount(true);
    const copy = document.querySelector<HTMLButtonElement>('button[aria-label="复制 /run"]')!;
    expect(copy).not.toBeNull();
    await act(async () => {
      copy.click();
    });
    expect(writeText).toHaveBeenCalledWith("/run");
    expect(document.body.textContent).toContain("已复制, 去 CLI 终端粘贴执行");
    // 复制不动键盘选中（行未激活 → 面板不关）
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });

  it("Esc 关面板", async () => {
    await mount(true);
    const input = document.querySelector<HTMLInputElement>('input[aria-label="搜索命令"]')!;
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});
