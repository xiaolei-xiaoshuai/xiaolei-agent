// ui/omb/src/xlb/xlb-bot-profiles.test.tsx
/**
 * 2026-10-29 loop 批 16: 壳侧 bot 档案体系守卫（方案 A · 创造机器人）。
 * 纯函数（归属切分/打标/建 bot/渐变）+ localStorage 双键 round-trip（含损坏兜底）
 * + XlbNewBotDialog mount（创建/置灰/色板/权限/Esc/点遮层）。
 * 注：回归约定 tests/regress/ 管 Python 侧；本文件 = 前端源码/行为守卫（同 xlb-onboarding.test 口径）。
 */
import { createElement } from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import {
  ARCHIVED_BOTS_LS_KEY,
  BOTS_LS_KEY,
  BOT_AVATAR_IMAGES,
  SESSION_BOT_LS_KEY,
  XLB_BOT_PERMISSIONS,
  XLB_BUILTIN_BOT,
  botAvatarGradient,
  createBotProfile,
  loadArchivedBots,
  loadSessionBotMap,
  loadUserBots,
  saveArchivedBots,
  saveSessionBotMap,
  saveUserBots,
  sessionsForBot,
  tagSessionForBot,
  visibleSessions,
  XlbNewBotDialog,
} from "./xlb-bot-profiles";
import type { XlbProviderRow } from "./xlb-api";
import type { XlbSession } from "../../../xiaolei-protocol/protocol";

// happy-dom 环境无全局 localStorage（jsdom 才有）→ 内存兜底, 行为与真 localStorage 一致（同 xlb-onboarding.test）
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

const S = (id: string): XlbSession => ({ id } as unknown as XlbSession);

function clearLs(): void {
  localStorage.removeItem(BOTS_LS_KEY);
  localStorage.removeItem(SESSION_BOT_LS_KEY);
  localStorage.removeItem(ARCHIVED_BOTS_LS_KEY);
}

describe("createBotProfile / botAvatarGradient（纯函数）", () => {
  it("名字 trim + 空 prompt/model → undefined + permission 默认 ask-first + id 前缀 bot_ + 非内置 + createdAt 入参", () => {
    const p = createBotProfile({ name: "  小美 ", hue: 210, systemPrompt: "  ", model: "  ", permission: "decide" }, 123);
    expect(p.name).toBe("小美");
    expect(p.hue).toBe(210);
    expect(p.avatar).toBe("/mascot-main.png"); // 未传 avatar → 降级第一张数字人图
    expect(p.systemPrompt).toBeUndefined();
    expect(p.model).toBeUndefined();
    expect(p.permission).toBe("decide");
    expect(p.builtin).toBe(false);
    expect(p.createdAt).toBe(123);
    expect(p.id.startsWith("bot_")).toBe(true);
    const p2 = createBotProfile({ name: "x", hue: 0 }, 123);
    expect(p2.permission).toBe("ask-first");
  });

  it("botAvatarGradient: 三阶 hsl（80/55/35）+ hue 归一（400→40, -5→355）", () => {
    expect(botAvatarGradient(145)).toBe("linear-gradient(135deg, hsl(145 70% 80%) 0%, hsl(145 60% 55%) 55%, hsl(145 70% 35%) 100%)");
    expect(botAvatarGradient(400)).toContain("hsl(40 ");
    expect(botAvatarGradient(-5)).toContain("hsl(355 ");
  });
});

describe("会话归属切分（sessionsForBot / tagSessionForBot, 纯函数）", () => {
  const sessions = [S("a"), S("b"), S("c"), S("d")];
  const alive = [XLB_BUILTIN_BOT.id, "bot_zha"];

  it("user bot = 只有打标到它的会话（别人打的 / 未打的不吞）", () => {
    const map = { b: "bot_zha", c: "bot_zha" };
    expect(sessionsForBot(sessions, map, "bot_zha", alive).map((s) => s.id)).toEqual(["b", "c"]);
  });

  it("内置桶 = 未打标 + 打标内置 + 指向已删 bot 的残留映射（回落, 不伪造归属）", () => {
    const map = { a: "bot_zha", c: "bot_gone" }; // c 指向已删 bot（不在 alive）→ 回落内置桶
    expect(sessionsForBot(sessions, map, XLB_BUILTIN_BOT.id, alive).map((s) => s.id)).toEqual(["b", "c", "d"]);
  });

  it("tagSessionForBot: 返回新 map 不 mutate 原 map; 内置桶 = 删 key（归属缺省即小雷, 不落 key）", () => {
    const map = { a: "bot_zha", b: "bot_zha" };
    const next = tagSessionForBot(map, "a", XLB_BUILTIN_BOT.id);
    expect(next).not.toBe(map);
    expect("a" in next).toBe(false);
    expect(map["a"]).toBe("bot_zha"); // 原 map 未动
    const next2 = tagSessionForBot(map, "d", "bot_zha");
    expect(next2["d"]).toBe("bot_zha");
    expect("d" in map).toBe(false);
  });
});

describe("localStorage 双键 round-trip + 损坏兜底", () => {
  afterEach(clearLs);

  it("loadUserBots: 缺席 → []; 损坏 JSON / 非数组 / 内置混入 / 缺 id → 各自过滤不抛", () => {
    expect(loadUserBots()).toEqual([]);
    localStorage.setItem(BOTS_LS_KEY, "{oops");
    expect(loadUserBots()).toEqual([]);
    localStorage.setItem(BOTS_LS_KEY, JSON.stringify([1, "x"]));
    expect(loadUserBots()).toEqual([]);
    localStorage.setItem(BOTS_LS_KEY, JSON.stringify([{ id: "b1", name: "甲", hue: 0, builtin: false, createdAt: 1 }, { ...XLB_BUILTIN_BOT }, { name: "no-id" }]));
    expect(loadUserBots().map((b) => b.id)).toEqual(["b1"]); // builtin 与缺 id 条目滤掉
  });

  it("saveUserBots → loadUserBots round-trip 保字段", () => {
    const bots = [createBotProfile({ name: "小美", hue: 262, systemPrompt: "毒舌", model: "agnes", permission: "full" })];
    saveUserBots(bots);
    const back = loadUserBots();
    expect(back).toHaveLength(1);
    expect(back[0].id).toBe(bots[0].id);
    expect(back[0].permission).toBe("full");
  });

  it("loadSessionBotMap: 缺席 → {}; 损坏 / 数组 → {}; round-trip 保打标", () => {
    expect(loadSessionBotMap()).toEqual({});
    localStorage.setItem(SESSION_BOT_LS_KEY, "not-json");
    expect(loadSessionBotMap()).toEqual({});
    localStorage.setItem(SESSION_BOT_LS_KEY, JSON.stringify(["a"]));
    expect(loadSessionBotMap()).toEqual({});
    const map = tagSessionForBot({}, "s1", "bot_zha");
    saveSessionBotMap(map);
    expect(loadSessionBotMap()).toEqual({ s1: "bot_zha" });
  });
});

// ── 2026-11-25: 会话隐藏旗过滤（visibleSessions 纯函数, OMB 口径） ─────────
describe("visibleSessions（隐藏过滤: 未隐藏保留, 隐藏滤除, 唯 active 例外）", () => {
  const list: XlbSession[] = [
    { ...S("a") },
    { ...S("b"), hidden: true },
    { ...S("c"), hidden: false },
  ];

  it("未隐藏保留 / 隐藏滤除", () => {
    expect(visibleSessions(list, null).map((s) => s.id)).toEqual(["a", "c"]);
  });

  it("hidden 且 = activeId → 仍保留（隐藏了正在看的会话它不突然消失, OMB parity）", () => {
    expect(visibleSessions(list, "b").map((s) => s.id)).toEqual(["a", "b", "c"]);
  });

  it("activeId 指向未隐藏会话 → 仅它自身享受例外, 其它 hidden 照滤", () => {
    expect(visibleSessions(list, "a").map((s) => s.id)).toEqual(["a", "c"]);
  });

  it("老快照无 hidden 键 → 按 false 处理（缺键 = 可见）", () => {
    const legacy = [S("x") as XlbSession];
    expect(visibleSessions(legacy, null).map((s) => s.id)).toEqual(["x"]);
  });
});

// ── 2026-11-25: 归档 bot 数据层（xlb-archived-bots-v1, 同容错口径） ─────────
describe("归档 bot round-trip + 损坏兜底（loadArchivedBots / saveArchivedBots）", () => {
  afterEach(clearLs);

  it("loadArchivedBots: 缺席 → []; 损坏 / 非数组 / 缺 archivedAt / builtin 混入 → 各自过滤不抛", () => {
    expect(loadArchivedBots()).toEqual([]);
    localStorage.setItem(ARCHIVED_BOTS_LS_KEY, "{oops");
    expect(loadArchivedBots()).toEqual([]);
    localStorage.setItem(ARCHIVED_BOTS_LS_KEY, JSON.stringify([1, "x"]));
    expect(loadArchivedBots()).toEqual([]);
    const good = { profile: { ...createBotProfile({ name: "小美", hue: 210 }), builtin: false }, archivedAt: 1000 };
    const badBuiltin = { profile: { ...XLB_BUILTIN_BOT }, archivedAt: 1000 };
    const noTs = { profile: { ...createBotProfile({ name: "x", hue: 0 }) } };
    localStorage.setItem(ARCHIVED_BOTS_LS_KEY, JSON.stringify([good, badBuiltin, noTs]));
    const back = loadArchivedBots();
    expect(back).toHaveLength(1);
    expect(back[0].profile.name).toBe("小美");
    expect(back[0].archivedAt).toBe(1000);
  });

  it("saveArchivedBots → loadArchivedBots round-trip 保档案 + 时刻", () => {
    const p = createBotProfile({ name: "小美", hue: 262, model: "agnes" });
    saveArchivedBots([{ profile: p, archivedAt: 2000 }]);
    const back = loadArchivedBots();
    expect(back).toHaveLength(1);
    expect(back[0].profile.id).toBe(p.id);
    expect(back[0].profile.model).toBe("agnes");
    expect(back[0].archivedAt).toBe(2000);
  });
});

// ── XlbNewBotDialog mount（创建/置灰/色板/权限/模型 chip/Esc/遮层） ─────────

const PROVIDERS: XlbProviderRow[] = [
  {
    name: "agnes",
    display_name: "Agnes",
    available: true,
    default_model: "agnes-flash",
    model_keyword: "agnes",
    auth_type: "api_key",
    supports_vision: true,
    force_non_stream: false,
    model_passthrough: false,
  },
  {
    name: "off",
    display_name: "关着",
    available: false,
    default_model: "nope",
    model_keyword: "nope",
    auth_type: "api_key",
    supports_vision: false,
    force_non_stream: false,
    model_passthrough: false,
  },
];

let root: Root | null = null;
let container: HTMLDivElement | null = null;

function mountDialog(props: {
  open?: boolean;
  onCreate?: (input: unknown) => void;
  onClose?: () => void;
}): void {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  root.render(
    createElement(XlbNewBotDialog, {
      open: props.open ?? false,
      providers: PROVIDERS,
      onCreate: (input) => props.onCreate?.(input),
      onClose: () => props.onClose?.(),
    }),
  );
}

afterEach(async () => {
  await act(async () => root?.unmount());
  root = null;
  container?.remove();
  clearLs();
});

function setNativeValue(el: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")!.set!;
  setter.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("XlbNewBotDialog（OMB CompanionNewBotDialog 皮 · 壳侧档案）", () => {
  it("open=false → 渲染 null; open=true → data-xlb-new-bot-dialog + 创建钮名字空置灰", async () => {
    await act(async () => mountDialog({ open: false }));
    expect(document.querySelector("[data-xlb-new-bot-dialog]")).toBeNull();
    await act(async () => mountDialog({ open: true }));
    const dlg = document.querySelector("[data-xlb-new-bot-dialog]");
    expect(dlg).not.toBeNull();
    const create = document.querySelector("[data-xlb-new-bot-create]") as HTMLButtonElement;
    expect(create.disabled).toBe(true);
  });

  it("填名字 → 创建钮亮; 点 2 号色板/权限/模型 chip → onCreate 收 trim 名 + 所选 hue/permission + chip 模型（off provider 不进 chip）", async () => {
    let created: unknown = null;
    await act(async () =>
      mountDialog({ open: true, onCreate: (i) => void (created = i) }),
    );
    const name = document.querySelector("[data-xlb-new-bot-dialog] input") as HTMLInputElement;
    await act(async () => setNativeValue(name, "  小美  "));
    const create = document.querySelector("[data-xlb-new-bot-create]") as HTMLButtonElement;
    expect(create.disabled).toBe(false);
    // 头像图片选择器（off provider 的 default_model 不进 chip; 只显 avail）
    const options = document.querySelectorAll("[data-xlb-bot-avatar-option]");
    expect(options.length).toBe(BOT_AVATAR_IMAGES.length);
    await act(async () => options[1].dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect((options[1] as HTMLButtonElement).getAttribute("aria-pressed")).toBe("true");
    // 权限三选（默认 先问我）
    const perms = document.querySelectorAll("[data-xlb-bot-perm] [role=radio]");
    expect(perms.length).toBe(XLB_BOT_PERMISSIONS.length);
    await act(async () => perms[2].dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect((perms[2] as HTMLButtonElement).getAttribute("aria-checked")).toBe("true");
    // 系统提示词 + 模型 chip（agnes-flash）
    const prompt = document.querySelector("[data-xlb-new-bot-dialog] textarea") as HTMLTextAreaElement;
    await act(async () => setNativeValue(prompt, "毒舌但不骂人"));
    const chip = Array.from(document.querySelectorAll("[data-xlb-new-bot-dialog] button")).find(
      (b) => (b.textContent ?? "").includes("agnes-flash"),
    ) as HTMLButtonElement;
    expect(chip).toBeDefined();
    await act(async () => chip.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    await act(async () => create.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    // 2026-12-10 P0 迁移（语义换防）: onCreate 载荷 += 云电脑面（computer 默认 local; 非 cloud 时
    // cloudBackend/machine 为 undefined）—— 旧 6 键断言保留, 新键如实补上
    expect(created).toEqual({
      name: "小美",
      hue: 145,
      avatar: BOT_AVATAR_IMAGES[1].src,
      systemPrompt: "毒舌但不骂人",
      model: "agnes-flash",
      permission: XLB_BOT_PERMISSIONS[2].value,
      computer: "local",
      cloudBackend: undefined,
      machine: undefined,
    });
  });

  it("Esc 关（onClose）+ 点遮层（target === 容器）也关; 名字空时点创建钮不回调", async () => {
    let closed = 0;
    let created = 0;
    await act(async () =>
      mountDialog({
        open: true,
        onClose: () => void closed++,
        onCreate: () => void created++,
      }),
    );
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    });
    expect(closed).toBe(1);
    // 遮层自身点击关（真实壳里 onClose → open 置 false → 组件返回 null; 测试里 open 恒 true, 只数 onClose）
    const overlay = document.querySelector("[data-xlb-new-bot-dialog]") as HTMLElement;
    await act(async () => overlay.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(closed).toBe(2);
    // 空名字创建钮置灰, 点击不回调
    const create = document.querySelector("[data-xlb-new-bot-create]") as HTMLButtonElement;
    await act(async () => create.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(created).toBe(0);
  });

  it("头像选择器槽位（2026-12-10 追加 4 变体）: 前 5 槽 src 顺序不变, 末 4 槽=新变体, 全部唯一可点", async () => {
    // 既有 5 槽顺序钉死 — 旧档案存的 src 字符串必须继续命中
    const legacy = [
      "/mascot-main.png",
      "/mascot-2.svg",
      "/mascot-3.svg",
      "/mascot-4.svg",
      "/mascot-ok.svg",
    ];
    for (let i = 0; i < legacy.length; i++) {
      expect(BOT_AVATAR_IMAGES[i].src).toBe(legacy[i]);
    }
    // 2026-12-10 追加的 4 个 Agnes img2img 变体（同脸不同姿态/配色）
    expect(BOT_AVATAR_IMAGES.slice(5).map((x) => x.src)).toEqual([
      "/mascot-code.svg",
      "/mascot-doc.svg",
      "/mascot-lab.svg",
      "/mascot-fun.svg",
    ]);
    // src / label 全唯一
    const srcs = BOT_AVATAR_IMAGES.map((x) => x.src);
    const labels = BOT_AVATAR_IMAGES.map((x) => x.label);
    expect(new Set(srcs).size).toBe(srcs.length);
    expect(new Set(labels).size).toBe(labels.length);

    await act(async () => mountDialog({ open: true, onCreate: () => undefined }));
    const options = document.querySelectorAll("[data-xlb-bot-avatar-option]");
    expect(options.length).toBe(BOT_AVATAR_IMAGES.length); // 动态跟随槽数（旧断言迁移点）
    // 点第 6 槽（第一个新变体）→ 选中态
    await act(async () =>
      options[5].dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    expect((options[5] as HTMLButtonElement).getAttribute("aria-pressed")).toBe("true");
  });
});
