import { readFileSync, existsSync, readdirSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * XlbShell 顶栏"样张"入口守卫（2026-10-24）。
 *
 * 入口链路：XlbShell 顶栏按钮 → window.open("/xlb-preview.html") →
 * - 浏览器/webserver: 同 8801 源新标签（真实数据口径）
 * - electron 壳: setWindowOpenHandler 命中 gateway.url 前缀 → 壳内单例 previewWin
 *   （main.mjs openPreview），绝不外弹默认浏览器。
 *
 * 源码级守卫（不重渲染整个 shell）: ① XlbShell.tsx 有"样张"按钮 + 正确的
 * window.open 目标；② main.mjs 的 windowOpenHandler 把同源 URL 路由进壳内窗；
 * ③ dist 已构建产物里入口字符串在位（dist 缺失则跳过, 不硬卡构建流程）。
 */
const here = dirname(fileURLToPath(import.meta.url));
const read = (rel: string) => readFileSync(join(here, rel), "utf8");

describe("XlbShell 设计样张入口", () => {
  it("顶栏按钮存在且打开 /xlb-preview.html", () => {
    const src = read("XlbShell.tsx");
    expect(src).toContain('title="打开设计样张（独立页）"');
    expect(src).toContain('window.open("/xlb-preview.html"');
  });

  it("electron 壳把同源 URL 收进壳内窗（不外弹）", () => {
    const main = read("../../electron-xlb/main.mjs");
    // windowOpenHandler 里 gateway.url 前缀命中 → openPreview()（壳内单例）
    expect(main).toMatch(/startsWith\(gateway\.url\)[\s\S]{0,80}openPreview\(\)/);
    // openPreview 单例: 未销毁时聚焦重开, 销毁后置 null 可重开
    expect(main).toContain('previewWin.on("closed", () => { previewWin = null; });');
    // tray 菜单也留有"设计样张"项（双入口）
    expect(main).toContain('{ label: "设计样张", click: () => openPreview() }');
  });

  it("构建产物含入口字符串（dist 缺失时跳过）", () => {
    const distRoot = join(here, "../../dist");
    if (!existsSync(join(distRoot, "xlb-preview.html"))) return; // 未构建不硬卡
    const assets = readFileSync(join(distRoot, "xlb-preview.html"), "utf8");
    expect(assets).toContain('data-skin="foundry"'); // 9 皮之一在位（防被旧构建覆盖回 3 皮版）
    expect(assets).toContain("renderDagLive"); // DAG 真实账本接线在位

    // 主 UI 产物（assets/*.js）必须含 orchestrate 端点字符串 —— DAG 面板已进主构建
    const assetsDir = join(distRoot, "assets");
    if (existsSync(assetsDir)) {
      const js = readdirSync(assetsDir)
        .filter((f) => f.endsWith(".js"))
        .map((f) => readFileSync(join(assetsDir, f), "utf8"))
        .join("\n");
      expect(js).toContain("/api/extensions/orchestrate");
      expect(js).toContain("编排"); // VIEWS「编排」项标签在位
    }
  });

  /**
   * DAG 编排面板进主 UI 的接线守卫：XlbShell ViewId "dag" + DagView 渲染行 +
   * api.orchestrate 调用，三处缺一面板就断链。
   */
  it("XlbShell 把编排视图接到 api.orchestrate", () => {
    const shell = read("XlbShell.tsx");
    expect(shell).toContain('"dag"'); // ViewId 联合 + VIEWS「编排」项
    expect(shell).toContain("DagView"); // import + 渲染行
    expect(shell).toContain("api.orchestrate"); // loadView fetch 分支
    const api = read("xlb-api.ts");
    expect(api).toMatch(/orchestrate: \(limit = 3\) =>/); // 一行式 + limit 夹 1..10
    expect(api).toContain("/api/extensions/orchestrate?limit=");
  });

  /**
   * DAG 面板依赖边多列渲染守卫（2026-10-24）：账本 tool_args 落 depends_on 后
   * DagView 拓扑分层画多列；无边数据回退单列 + 注脚（不崩、不画假边）。
   */
  it("DagView 有依赖边时按拓扑层多列铺", () => {
    const src = read("xlb-views/DagView.tsx");
    expect(src).toContain("const hasDeps = run.edges.length > 0;");
    expect(src).toContain("依赖 ← "); // 节点卡上 dep 行
    expect(src).toContain("depOf"); // 边索引（悬空边过滤在位）
  });

  /**
   * 节点详情「查看全文」接线守卫（2026-10-24）：api.orchestrateRun（per-run
   * 账本行全文端点）+ XlbShell 把 api 传给 DagView + DagView 按钮三处缺一即断链。
   */
  it("DagView 查看全文端到端接线（api → shell → view）", () => {
    const api = read("xlb-api.ts");
    expect(api).toContain("orchestrateRun");
    expect(api).toContain("/api/extensions/orchestrate/run?ts=");
    expect(api).toContain("XlbOrchRunFull");
    const shell = read("XlbShell.tsx");
    expect(shell).toMatch(/<DagView[^>]*api=\{api\}/); // 主 UI 传 api（样张页无则降级）
    const view = read("xlb-views/DagView.tsx");
    expect(view).toContain('查看全文'); // 详情卡按钮
    expect(view).toContain("正在展开全文…"); // loading 态
  });

  /**
   * 主 UI 9 皮 token 完整性守卫（2026-10-24）：SKIN_IDS 的每一套皮必须在
   * styles.css 有 `[data-skin="…"]` 块且定义 --color-accent / --color-app，
   * 否则换到该皮时 ViewKit（--color-* 变量）整页掉回 :root 默认值。
   * 实测（Playwright 9 皮循环）：computed --color-accent/--color-app 与源表一致。
   */
  it("styles.css 覆盖 SKIN_IDS 全部 10 套皮 token 块", () => {
    const css = read("../styles.css");
    const skins = read("../lib/skins.ts");
    const arr = skins.match(/SKIN_IDS\s*=\s*\[([^\]]*)\]/)?.[1] ?? "";
    const skinIds = [...arr.matchAll(/"([a-z-]+)"/g)].map((m) => m[1]);
    expect(skinIds.length).toBe(10); // 10 皮全集（skins.ts 是唯一皮清单源；2026-12-06 增 aurora）
    for (const id of skinIds) {
      const m = css.match(new RegExp(`\\[data-skin="${id}"\\]\\s*\\{([^}]*)\\}`));
      expect(m, `styles.css 缺 [data-skin="${id}"] 块`).toBeTruthy();
      expect(m![1]).toContain("--color-accent"); // ViewKit 主色源
      expect(m![1]).toContain("--color-app"); // 页面底色
    }
  });

  /**
   * 皮对比度机器守卫（2026-10-24）：跑 OMB 自带 WCAG 校验（52 对 × 9 皮，
   * 文本/表面从 CSS 解析）。midnight 有 2 个 known-upstream 缺口带 baseline
   * 下限（3.65/3.10）——**不劣化即过**，退出码 0。改任何皮 token 块后
   * 跑 `npm run check:contrast` 或本用例兜底。
   */
  it("9 套皮 WCAG 对比度不劣化（check-skin-contrast exit 0）", () => {
    const script = join(here, "../../scripts/check-skin-contrast.mjs");
    expect(existsSync(script)).toBe(true);
    const out = execFileSync("node", [script], { encoding: "utf8", timeout: 60_000 });
    // 8 皮全过 + midnight 2 个 known baseline（"known upstream gaps" 段）
    expect(out).toContain("✓ meadow");
    expect(out).toContain("✓ foundry");
    expect(out).toContain("known upstream gaps");
  }, 90_000);
});
