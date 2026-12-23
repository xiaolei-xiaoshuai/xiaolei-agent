// ui/omb/src/xlb/xlb-micro-interactions.test.ts
/**
 * 任务#5 微交互守卫（2026-10-25, 源码守卫——CSS 作用域在 XlbShell 局部 <style> 块,
 * 类名接线分散在多文件, 行为断言成本高, 锁"在位 + 语义"）：
 * 1. 视图切换过渡 xlb-view-in（key={view} 重放 + prefers-reduced-motion 关闭）；
 * 2. 会话行 hover（2026-10-27 loop 批 1 起迁 OMB 卡片皮 hover:bg-raised/40, .xlb-row 旧皮撤除）；
 * 3. 行卡 hover 抬升（.xlb-card-hover, 至少 Tools/Mcp 两处在用）。
 * 全限 .xlb-app 作用域（防泄漏到 OMB 主 UI）——断言选择器前缀在位。
 */
import { describe, expect, it } from "vitest";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";

function src(rel: string): string {
  return readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");
}

const shell = src("./XlbShell.tsx");
// 2026-10-27 loop 批 5: 模型 chip（PILL 自由输入行迁入此组件）
const modelChip = src("./xlb-model-chip.tsx");
const tools = src("./xlb-views/ToolsView.tsx");
const mcp = src("./xlb-views/McpView.tsx");
const viewkit = src("./xlb-views/ViewKit.tsx");

describe("xlb 微交互（任务#5）", () => {
  it("视图切换过渡：key={view} 重放 xlb-view-in + keyframes + reduced-motion 门", () => {
    expect(shell).toContain('key={view}');
    expect(shell).toContain('className="xlb-view-in"');
    expect(shell).toContain("@keyframes xlb-view-in");
    expect(shell).toContain("prefers-reduced-motion: reduce");
  });

  it("微交互 CSS 全限 .xlb-app 作用域（防泄漏 OMB 主 UI）", () => {
    for (const rule of [".xlb-app .xlb-view-in", ".xlb-app .xlb-card-hover"]) {
      expect(shell, `缺作用域规则 ${rule}`).toContain(rule);
    }
  });

  it("会话行 hover（2026-10-27 loop 批 1 迁移: .xlb-row 旧皮撤除 → OMB 卡片皮 hover:bg-raised/40 + data-xlb-session-row 接线）", () => {
    expect(shell).toContain("transition-colors hover:bg-raised/40");
    expect(shell).toContain("data-xlb-session-row");
    // 死样式清场（规则 + reduced-motion 行 + JSX 引用全撤）
    expect(shell).not.toContain(".xlb-app .xlb-row{");
  });

  it("行卡 hover 抬升（.xlb-card-hover 规则 + Tools/Mcp 至少两处在用）", () => {
    expect(shell).toContain(".xlb-app .xlb-card-hover:hover");
    expect(tools).toContain("xlb-card-hover");
    expect(mcp).toContain("xlb-card-hover");
  });

  it("骨架加载（ViewKit LoadingCards）复 OMB shimmer keyframe + reduced-motion 双保险", () => {
    // 旧本地 @keyframes xlb-shimmer 无守卫, 撤掉改走 styles.css L1449 shimmer;
    // 守卫模式对齐 L1488-1515（media + [data-reduced-motion] 属性双保险, 静止留灰底）
    expect(viewkit).toContain("xlb-skel");
    expect(viewkit).toContain("animation: shimmer 1.4s linear infinite");
    expect(viewkit).toContain("@media (prefers-reduced-motion: reduce)");
    expect(viewkit).toContain('data-reduced-motion="true"');
    expect(viewkit).not.toContain("xlb-shimmer");
  });

  it("流式光标挂 OMB caret-blink（styles.css L1271, 真打字闪烁）, 删本地 xlb-blink + reduced-motion 守卫", () => {
    expect(shell).toContain("animation: caret-blink 1s step-end infinite");
    expect(shell).not.toContain("xlb-blink");
    expect(shell).toContain(".xlb-cursor{ animation: none }");
  });

  it("XlbMarkdown 死文件已删（M1.2 起流式/历史全走 OMB ChatMarkdown, 全仓库零引用）", () => {
    // happy-dom 下 import.meta.url 可能非 file scheme → cwd 兜底（vitest 从 ui/omb 根起）
    const p = resolve(process.cwd(), "src/xlb/XlbMarkdown.tsx");
    expect(existsSync(p)).toBe(false);
  });
});

/**
 * 2026-10-26 批 2 质感守卫（源码级, 同任务#5 手法）：
 * settled 审批卡接线 / 模型输入 PILL 皮 / Wf·Dag 行卡 hover 抬升。
 */
const wf = src("./xlb-views/WfView.tsx");
const dag = src("./xlb-views/DagView.tsx");

describe("xlb 质感补齐（2026-10-26 批 2）", () => {
  it("已决审批卡留场：resolvedApprovals state + settled 块传 resolved={r.decision} + 切会话/done/error 四处清", () => {
    expect(shell).toContain("const [resolvedApprovals, setResolvedApprovals] = useState");
    // decide: 摘 pending 后入 resolved（封顶 5 条）
    expect(shell).toContain("setResolvedApprovals((cur) => [{ req, decision }, ...cur].slice(0, 5))");
    // 渲染区 settled 卡（降级单行, 无按钮）
    expect(shell).toContain("resolved={r.decision}");
    // 清理点: 切会话 effect 2 处 + done + error = 4
    const clears = shell.match(/setResolvedApprovals\(\[\]\)/g) ?? [];
    expect(clears.length).toBe(4);
  });

  it("模型输入 PILL 皮：xlb-pill-input + focus 描边走 accent token + 进 reduced-motion 守卫", () => {
    // 2026-10-27 loop 批 5 迁移: 自由输入行随 OMB 模型 chip 下拉走组件（顶栏裸 input 撤除）,
    //   类与 focus 描边 CSS 仍在壳内 <style> 块; 断言拆两半——类在组件, CSS 在壳
    expect(modelChip).toContain('className="xlb-pill-input w-full"');
    expect(shell).toContain(".xlb-app .xlb-pill-input:focus{ border-color: var(--color-accent) }");
    expect(shell).toContain(".xlb-app .xlb-pill-input{ transition: none }");
  });

  it("Wf/Dag 行卡 hover 统一 xlb-card-hover（不再各自手写）", () => {
    expect(wf).toContain("xlb-card-hover");
    expect(dag).toContain("xlb-card-hover");
  });
});

/**
 * 2026-10-26 批 4 玻璃拟态守卫（源码级）：顶栏 glass-bar / SkinPicker 浮层 glass-surface。
 * 玻璃类派生自皮肤 token（styles.css L1029+），9 皮肤零额外改动;
 * prefers-reduced-transparency + forced-colors 双兜底在 styles.css 内（L1082/L1095/L1170+）。
 */
const skinpicker = src("./SkinPickerPanel.tsx");

describe("xlb 玻璃拟态（2026-10-26 批 4）", () => {
  it("顶栏挂 glass-bar 玻璃条且不再裸 panel 实底（玻璃层接管背景）", () => {
    expect(shell).toContain('className="glass-bar"');
    // glass-bar::before 需要定位父级（批 5 迁移: 顶栏 display flex→grid 三栏 OMB 化,
    //   旧正则顺带锁了 display:"flex"——语义核心是 position: "relative", 迁移去掉 display 断言）
    expect(shell).toMatch(/position: "relative",\s*\n\s*display: "grid",/);
  });

  it("顶栏 glass-bar 带正 z-index：皮肤浮层才能盖过主内容区（2026-11-24 修复）", () => {
    // 根因：glass-bar 与 glass-scroller 都 isolation:isolate（各自 stacking context），
    // header 无 z-index(auto) 且 main 在 DOM 中排其后 → 浮层 z-50 被困在 header 上下文内，
    // 被主内容区盖住，皮肤按钮点不到。给 header 正 z-index 即可让浮层越过去。
    const css = src("../styles.css");
    const m = css.match(/\.glass-bar\s*\{([^}]*)\}/);
    expect(m, ".glass-bar 规则缺失").toBeTruthy();
    expect(m![1]).toMatch(/z-index:\s*[1-9]\d*/);
  });

  it("SkinPicker 下拉浮层 glass-surface（撤实底 bg-panel + 自绘 shadow-lg, 玻璃类自带）", () => {
    expect(skinpicker).toContain("glass-surface");
    expect(skinpicker).not.toContain("bg-panel p-3 shadow-lg");
  });
});

/**
 * 2026-10-26 批 5 呼吸脸守卫（源码级）：busy 期 XlbBusyPresence（WorkingDots +
 * thinking-shimmer 轮换短语）, live 出字后让位; 挂载条件锁在 shell 源码。
 */
const presence = src("./xlb-presence.tsx");

describe("xlb 呼吸脸（2026-10-26 批 5）", () => {
  it("shell 在 busy && !live 时挂 XlbBusyPresence（live 出字让位, 不与 ⏳ 状态行重复）", () => {
    expect(shell).toContain("busy && active && !live && <XlbBusyPresence />");
  });

  it("presence 走 OMB 现成视觉（status-pulse 呼吸点 + thinking-shimmer + 4 短语轮换）", () => {
    expect(presence).toContain("WorkingDots");
    expect(presence).toContain("thinking-shimmer animate-shimmer");
    expect(presence).toContain("PHRASES[idx % PHRASES.length]");
  });

  it("since 必须是毫秒：WorkingTimer 按 Date.now()-since 算（2026-11-24 56 年 bug）", () => {
    // 根因：startedAt = Date.now()/1000（秒）传给 WorkingTimer，后者按毫秒算 →
    // Date.now() - since ≈ 1.79e12ms → formatElapsed 显示 29895396m（≈56 年）。
    expect(presence).toMatch(/useState\(\(\) => Date\.now\(\)\)/);
    // 只看实际赋值行，不误伤注释里对旧代码的引用（2026-11-24 曾因此假红）
    const assign = presence.match(/useState\(\(\) => [^\n]+\)/g) || [];
    expect(assign.every((line) => !line.includes("1000"))).toBe(true);
  });
});

/**
 * 2026-10-26 批 D 聊天列 OMB 质感守卫（源码级）：玻璃滚动层 / 气泡 /
 * data-message-row hover 动作条 / tabular-nums 时间戳 / 跨天分隔 /
 * xlb-message-actions 去 i18n 依赖 / 聊天列运动双守卫。
 * 批 10（2026-10-28）：气泡圆角 23px → 16px（rounded-2xl）。理由：5199 实测气泡圆角
 * 即 16px（rounded-2xl），旧皮源 OMB SIMPLE_BUBBLE 标注 23px 与 5199 实测不符，
 * 以实测赢——loop 目标=样子对齐 5199。侧栏 width 280 → 288（OMB simple 侧栏源皮
 * w-[288px]，5199 同款）。user 泡色 beige #f2e9dc 不改（5199 蓝 #0076d4 是 Ziggy demo
 * 的 mascot hue 动态叠加，meadow 皮自身 user 泡即米色，改 token 会撞 check-skin-contrast
 * meadow bubble 13 对守卫）。
 */
const msgActions = src("./xlb-message-actions.tsx");
const dayDivider = src("./xlb-day-divider.tsx");

describe("xlb 聊天列 OMB 质感（2026-10-26 批 D；批 10：16px 泡 rounded-2xl, 旧 23px 皮源实测不符, 实测赢）", () => {
  it("聊天列套 OMB GlassScroller 玻璃滚动层 + chat-column 居中列 + 16px(rounded-2xl) 气泡 + hover 动作条 + 时间戳", () => {
    expect(shell).toContain("GlassScroller");
    expect(shell).toContain('className="chat-column"');
    expect(shell).toContain("rounded-2xl");
    expect(shell).toContain("data-message-row");
    expect(shell).toContain("MessageActions");
    expect(shell).toContain("tabular-nums");
  });

  it("批 10 → 批 13：侧栏展开态 width 320（5199 样子 = 320, 用户拍板对齐; 批 10 曾定 288 = OMB 皮常量, 5199 实态 320 赢）; 2026-11-25 折叠态 52px 竖条", () => {
    // 展开态仍为 320（折叠态 52, 见 sidebarCollapsed 三元）
    expect(shell).toContain("width: sidebarCollapsed ? 52 : 320");
    expect(shell).not.toContain("width: 288");
  });

  it("跨天分隔走 xlb-day-divider（XlbMessage.ts 驱动 + dayKey 跨天判定, ts 缺席不插）", () => {
    expect(dayDivider).toContain("XlbDayDivider");
    expect(dayDivider).toContain("export function dayKey");
    expect(shell).toContain("XlbDayDivider");
    expect(shell).toContain("dayKey(");
  });

  it("xlb-message-actions 拷自 OMB MessageActions: i18n 查表换中文 literal, 不引入 i18n 依赖", () => {
    expect(msgActions).toContain("更多操作");
    expect(msgActions).not.toContain("@/lib/i18n");
    expect(msgActions).toContain("usePopoverDismiss");
    expect(msgActions).toContain("MESSAGE_ROW");
  });

  it("聊天列运动双守卫（prefers-reduced-motion media + :root[data-reduced-motion] 属性镜像）", () => {
    expect(shell).toContain(".xlb-app [data-message-row]{ animation: none }");
    expect(shell).toContain(':root[data-reduced-motion="true"] .xlb-app [data-message-row]');
  });
});

/**
 * 2026-10-26 mascot Maus 全运动版守卫（源码级，任务#23）：
 * xlb-mascot.tsx = OMB 纯数据资产（MASCOT_BODIES + cursor-face-data）+ 自写简化 SVG 渲染器；
 * 壳接线 = busy→working / done→2.6s happy 庆祝窗口 / 否则 idle，composer 右侧挂 84px 小雷。
 * 2026-12-11 形象统一: 壳不再用 XlbMaus 渲染小雷（头像/吉祥物均撤, 换 XlbBotAvatar 数字人图）,
 *  mascot 组件本体保留（reduced-motion 用例依赖）, 壳内三态接线 + 庆祝窗口已撤。
 */
const mascot = src("./xlb-mascot.tsx");

describe("xlb mascot Maus（2026-10-26）", () => {
  it("mascot 单源 = OMB 纯数据资产（mascot-bodies + cursor-face-data），砍掉重模块（store/CursorAvatar/i18n/canvas）", () => {
    expect(mascot).toContain("MASCOT_BODIES");
    expect(mascot).toContain("cursor-face-data");
    expect(mascot).toContain("EXPRESSIONS");
    expect(mascot).toContain("mouthFrame");
    // 锁砍：不拖 OMB 运行时重依赖
    expect(mascot).not.toContain("@/state/store");
    expect(mascot).not.toContain("components/CursorAvatar");
    expect(mascot).not.toContain("@/lib/i18n");
    expect(mascot).not.toContain("<canvas");
  });

  it("形象统一（2026-12-11）: 壳不再用 XlbMaus 渲染小雷头像/吉祥物, 撤 mausCelebrateUntil 庆祝窗口", () => {
    // 小雷形象统一为数字人图片（XlbBotAvatar + XLB_BUILTIN_BOT）后, 壳内不再挂动画 Maus:
    // composer / 空态两处 XlbMaus 撤, 庆祝窗口三态（mausCelebrateUntil/celebrateMaus）一并撤
    expect(shell).not.toContain("mausCelebrateUntil");
    expect(shell).not.toContain("celebrateMaus");
    expect(shell).not.toContain('<XlbMaus');
  });

  it("composer 右侧小雷 = 数字人图片（XlbBotAvatar + XLB_BUILTIN_BOT, 52px 圆形; 2026-12-11 形象统一, 动画 Maus + 柔光晕撤）", () => {
    expect(shell).toContain('<XlbBotAvatar profile={XLB_BUILTIN_BOT} size={52} className="rounded-full" />');
    // 空态 hero 同款（96px 圆形）
    expect(shell).toContain('<XlbBotAvatar profile={XLB_BUILTIN_BOT} size={96} className="rounded-full" />');
    // .xlb-maus-aura 柔光晕不再被壳引用（撤除）
    expect(shell).not.toContain('className="xlb-maus-aura"');
    // mascot 组件本体仍在（reduced-motion 用例依赖）, 壳只是不再 import 它
    expect(mascot).toContain("aria-hidden={label ? undefined : true}");
  });

  it("reduced-motion 双保险（media + 壳内 data-reduced-motion 属性），命中时停 rAF 画静止脸", () => {
    expect(mascot).toContain("prefers-reduced-motion: reduce");
    expect(mascot).toContain('"data-reduced-motion"');
    expect(mascot).toContain("reduced ? \"\" : bodyTransform");
  });
});

/**
 * 2026-10-26 任务#24 守卫（源码级）：
 * ① xlb-apps-panel.tsx = OMB PluginsPanel 玻璃骨架（glass-popup-frame + scrim 兄弟层 +
 *    glass-popup 对话框 + filter pills + 搜索框 + facet chips + 卡片网格），
 *    数据源 = xlb 只读后端（listPlugins + listMcp），砍 OMB Composio 数据层 / store / i18n，
 *    MCP 无 connect 端点 → 只读 + 「CLI /mcp」引导；
 * ② xlb-new-menu.tsx = OMB 侧栏 ＋ 下拉（46px Plus 钮 + useMenuMotion 开合运动 +
 *    w-52 bg-menu 玻璃卡 + kbd 提示），项 = 壳真实能力（新会话 / ⌘K 命令面板 / Apps 面板）；
 * ③ 壳接线 = nav 底部 OMB puzzle 钮（aria-pressed 开合态）+ 会话列「＋」下拉替换旧 accent 块按钮。
 * reduced-motion：面板/下拉入场走 animate-pop-in（styles.css L1489/L1507 既有双守卫），未引入新 keyframe。
 */
const appsPanel = src("./xlb-apps-panel.tsx");
const newMenu = src("./xlb-new-menu.tsx");

describe("xlb Apps 玻璃面板 + ＋ 下拉（2026-10-26 任务#24）", () => {
  it("Apps 面板 OMB 玻璃骨架：glass-popup-frame + glassPopupFrameStyle + scrim 兄弟层 + glass-surface popup + rounded-[24px] + 自点即关", () => {
    expect(appsPanel).toContain("glass-popup-frame");
    expect(appsPanel).toContain("glassPopupFrameStyle()");
    expect(appsPanel).toContain("glass-scrim pointer-events-none absolute inset-0");
    expect(appsPanel).toContain("glass-surface glass-popup animate-pop-in relative flex max-w-[780px] flex-col overflow-hidden rounded-[24px]");
    expect(appsPanel).toContain("event.target === event.currentTarget && onClose()");
  });

  it("两 filter 面（插件 / MCP 服务器 pills）+ OMB 搜索框 + facet chips + 卡片网格（grid-cols-1 xl:grid-cols-2）", () => {
    expect(appsPanel).toContain("data-xlb-apps-surface");
    expect(appsPanel).toContain("aria-pressed={surface === s}");
    expect(appsPanel).toContain("rounded-full bg-control/70 px-3.5 focus-within:ring-1 focus-within:ring-accent");
    expect(appsPanel).toContain("data-xlb-apps-facet");
    expect(appsPanel).toContain("grid grid-cols-1 items-start gap-x-6 gap-y-1 xl:grid-cols-2");
    expect(appsPanel).toContain("data-xlb-app-tile");
  });

  it("数据源 = xlb 只读后端（listPlugins + listMcp），砍 OMB Composio 数据层 / store / i18n / connect 动作；MCP 引导走 CLI /mcp", () => {
    expect(appsPanel).toContain("api.listPlugins()");
    expect(appsPanel).toContain("api.listMcp()");
    expect(appsPanel).toContain("连接 / 断开走 CLI /mcp");
    expect(appsPanel).not.toContain("@/state/store");
    expect(appsPanel).not.toContain("@/lib/i18n");
    expect(appsPanel).not.toContain("openConnectUrl");
    expect(appsPanel).not.toContain("Composio");
  });

  it("＋ 下拉 OMB 骨架：5199 advanced 顶行钮皮 size-8 rounded-md 透明（批 11 迁移: 旧批 6 30px 圆 raised/50 撤; 批 6 迁移记录: 原 46px 方块）+ useMenuMotion（关动 200ms / reduced-motion 直接卸, OMB MenuMotion 复用）+ w-52 bg-menu 玻璃卡 + kbd 提示", () => {
    expect(newMenu).toContain("size-8 shrink-0 items-center justify-center rounded-md"); // 批 11: 5199 OMB advanced 钮皮（Sidebar.tsx L1695 size-8 rounded-md）
    expect(newMenu).toContain("hover:bg-raised hover:text-ink"); // 5199 同款 hover 皮（旧 text-ink 常显撤）
    expect(newMenu).not.toContain("rounded-full bg-raised/50"); // 批 11: 旧 SIMPLE_TOP_BUTTON 30px 圆皮撤
    expect(newMenu).toContain("useMenuMotion(open)");
    expect(newMenu).toContain("w-52 rounded-xl border border-hairline/50 bg-menu py-1.5 shadow-2xl");
    expect(newMenu).toContain("motion.exitProps");
    expect(newMenu).toContain("border-hairline/50 px-1.5 py-0.5 font-sans text-[11px]");
    expect(newMenu).not.toContain("@/state/store");
    expect(newMenu).not.toContain("@/lib/i18n");
    const menuMotion = src("../components/MenuMotion.tsx");
    expect(menuMotion).toContain("MENU_MOTION_MS");
    expect(menuMotion).toContain("prefers-reduced-motion: reduce");
  });

  it("壳接线：nav 底部 OMB puzzle 钮（46px + aria-pressed）→ 开 Apps 面板；会话列「＋」下拉替换旧块按钮；面板挂载（批 15 迁移: Apps 钮撤除收进 ＋ 菜单, 锚点 xlb-rail-apps → xlb-menu-apps）", () => {
    expect(shell).toContain('dataTour: "xlb-menu-apps"'); // 批 15: 旧 data-tour="xlb-rail-apps" 行锚点作废（视图行整组撤除）
    expect(shell).toContain("aria-pressed={apps !== null}");
    expect(shell).toContain('setApps(apps === null ? "plugins" : null)');
    expect(shell).toContain("<XlbAppsPanel api={api} open={apps !== null}");
    expect(shell).toContain("<XlbPlusMenu");
    expect(shell).toContain('onSelect: () => setApps("plugins")');
    // 旧 accent 块「＋ 新会话」按钮已撤（由 ＋ 下拉接管）
    expect(shell).not.toContain("＋ 新会话");
  });
});

describe("xlb 侧栏 OMB 化 + composer 圆钮（2026-10-27 loop 批 1: 5199 对齐）", () => {
  it("会话列: 旧 OMB 搜索框已退役（2026-12-10 拍板「侧栏只显示机器人」, 会话历史走 Search History 工具）→ 过滤口径 = visibleList（visibleSessions 纯函数: 未隐藏或正是 active, 过滤只在壳侧）+ data-xlb-session-row 皮保留 + 空态「还没有会话，先开一个吧」", () => {
    // 2026-12-11 迁移（语义换防）: 搜索框/搜索过滤断言退役 → 纯函数过滤 + 行皮保留
    expect(shell).toContain("const visibleList = useMemo(() => visibleSessions(sessions, active?.id ?? null), [sessions, active]);");
    expect(shell).toContain("data-xlb-session-row");
    expect(shell).not.toContain("data-xlb-session-search");
    // 空态话术（chat 主列）
    expect(shell).toContain("还没有会话，先开一个吧");
  });

  it("会话项 OMB 卡片皮（icon 槽 + 名称行 + 右侧时间 tabular-nums + rounded-xl hover:bg-raised/40, 旧 xlb-row 皮撤除）", () => {
    // 2026-11-25 迁移（语义换防）: 会话行重构为 XlbSessionRow（div role=button + 内层 ⋯ 按钮,
    // 旧「整行 button 里再套 button」非法结构撤除）; 行尾 hover ⋯ 菜单仅一项「隐藏会话」两步 arming。
    expect(shell).toContain("data-xlb-session-row");
    expect(shell).toContain("group relative flex w-full min-w-0 cursor-pointer items-start gap-2.5 rounded-xl px-2 py-2 text-left transition-colors hover:bg-raised/40");
    expect(shell).toContain('role="button"');
    expect(shell).toContain("data-xlb-session-more");
    expect(shell).toContain("mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-lg bg-control/70 text-accent");
    expect(shell).toContain("tabular-nums text-ink-tertiary");
    // 隐藏菜单（两步 arming: 首点「确认隐藏？(3s)」, 次点才 onHide）
    expect(shell).toContain("data-xlb-session-menu");
    expect(shell).toContain("data-xlb-session-hide");
    expect(shell).toContain("确认隐藏？(3s)");
    // 旧皮撤除：xlb-row 不再用于会话项
    expect(shell).not.toContain('className="xlb-row"');
    // 旧「整行 button」结构撤除（button-in-button 非法 HTML）→ 外行 div 可聚焦
    expect(shell).toContain("tabIndex={0}");
  });

  it("侧栏底用户行（批 6 迁移: OMB SidebarProfileMenu 卡片皮 min-h-[46px] rounded-xl + InitialsAvatar bg-raised; 旧 border-t px-4 py-3 行皮撤除）", () => {
    expect(shell).toContain("data-xlb-user-row");
    expect(shell).toContain("本地 Agent · 8001");
    expect(shell).toContain("flex min-h-[46px] min-w-0 flex-1 items-center gap-3 rounded-xl px-3 py-2"); // 批 6 迁移: OMB 46px 卡片皮; 批 12 迁移: 卡片加 min-w-0 flex-1（OMB L2143 容器形）
    expect(shell).toContain("rounded-full bg-raised font-medium text-ink-secondary"); // InitialsAvatar 28 皮（字号 28*0.38≈11）
  });

  it("composer 钮改 OMB 圆图标钮皮（发送 Send / 停止 Square / 重新生成 RotateCw, 旧长方块钮撤除）", () => {
    expect(shell).toContain("data-xlb-composer-send");
    expect(shell).toContain("rounded-full bg-accent text-accent-ink");
    expect(shell).toContain("data-xlb-composer-stop");
    expect(shell).toContain("rounded-full border border-danger/40 text-danger");
    expect(shell).toContain("data-xlb-composer-retry");
    expect(shell).toContain("border border-hairline/60 text-ink-secondary");
    // 旧发送块钮（padding 6px 14px + fontWeight 600）与旧重新生成钮已撤
    expect(shell).not.toContain("padding: \"6px 14px\"");
    expect(shell).not.toContain("↻ 重新生成");
    expect(shell).toContain("Send, Server");
  });
});

describe("xlb 聊天列 OMB 化（2026-10-27 loop 批 2: 5199 对齐）", () => {
  it("apiErr 告警盒 OMB 化 + 重试 pill（重拉会话列表; 旧 danger 描边纯文本卡撤除）", () => {
    expect(shell).toContain("data-xlb-apierr-card");
    expect(shell).toContain("data-xlb-apierr-retry");
    expect(shell).toContain("rounded-xl border border-danger/40 bg-danger/10 px-3 py-2");
    expect(shell).toContain("<RefreshCw size={12}");
    // 旧卡皮（danger 硬描边 + card 底）撤除
    expect(shell).not.toContain("border: \"1px solid var(--color-danger)\"");
  });
});

describe("xlb 消息区 OMB 化（2026-10-27 loop 批 3: 5199 对齐）", () => {
  it("后端警告「⚠️ 本轮无最终答复」→ OMB 告警玻璃卡（同源 danger 皮 + 重试 pill 复用 regenerate）", () => {
    expect(shell).toContain("data-xlb-warn-card");
    expect(shell).toContain("data-xlb-warn-retry");
    // 检测 = 后端固定文案前缀（session_adapter.py L1228 单源生成）
    expect(shell).toContain('m.content.startsWith("⚠️ 本轮无最终答复")');
    // 卡皮 = apiErr 同源（danger 玻璃 + ⚠ + 文案剥 emoji 前缀）
    expect(shell).toContain("rounded-xl border border-danger/40 bg-danger/10 px-3 py-2");
    expect(shell).toContain('m.content.replace(/^⚠️\\s*/, "")');
    // 「重试」pill 语义 = 截断到最后一条 user 消息重跑（复用 composer 重新生成 handler）
    expect(shell).toContain("onClick={() => void regenerate()}");
    expect(shell).toContain("rounded-full border border-danger/40 bg-raised/60 px-2.5 py-1");
    // pill 只在会话最后一条时出（更早的警告点它重跑的是「最后一轮」, 语义错位）
    expect(shell).toContain("i === messages.length - 1");
  });

  it("ToolSteps 头右槽 OMB run box 化（chevron + X 常显双钮; collapsed 初值 >6; X=dismissed 摘卡）", () => {
    const ts = src("./ToolSteps.tsx");
    expect(ts).toContain("useState(steps.length > 6)"); // OMB VerifyCard L36 defaultCollapsed
    expect(ts).toContain("<X size={14}"); // OMB run box X 关闭钮（VerifyCard L63）
    expect(ts).toContain("setDismissed(true)");
    // 旧「many 才出 chevron」条件撤除（run box chevron 常显）
    expect(ts).not.toContain("const many = steps.length > 6;");
  });

  it("开非 running 会话直接拉账本回放（/events 挂死时步骤条不再永空; live 已有数据不覆盖）", () => {
    expect(shell).toContain('if (s.status !== "running") refreshLedgerSteps();');
    // 旧防线仍在: live 步骤优先（账本回放只填空, 不清 live 数据）
    expect(shell).toContain("setSteps((cur) => (cur.length ? cur : rows));");
  });
});

describe("xlb 侧栏 OMB 化（2026-10-27 loop 批 6: 48px 竖排 rail 撤除 → 面板/会话可折叠分组 + 默认皮 meadow）", () => {
  const shellSrc = src("./XlbShell.tsx");
  const menuSrc = src("./xlb-new-menu.tsx");
  const mainEntry = src("./main.tsx");

  it("侧栏结构: 「面板」组 OMB SectionHeader 皮 + VIEWS 行 NavRow 皮; onboarding 锚点原样保留（xlb-rail-*）（批 15 迁移: 面板组 8 行 + 会话组头整组撤除, NavRow 皮与 xlb-rail-* 锚点作废 → 侧栏 = 小雷 bot 行 + 其下对话; 仅保留 apps 接线断言, 撤除面转 not 负断言）", () => {
    expect(shellSrc).toContain("aria-pressed={apps !== null}");
    // 批 15 撤除面（负断言: 面板/会话组头 + OMB NavRow 皮 + xlb-rail-* 锚点 均已不在）
    expect(shellSrc).not.toContain("data-xlb-panels-group");
    expect(shellSrc).not.toContain("data-xlb-sessions-group");
    expect(shellSrc).not.toContain("text-[12px] font-semibold text-ink-secondary"); // OMB SectionHeader 皮随面板组撤
    expect(shellSrc).not.toContain("relative flex w-full min-h-9 items-center gap-3 rounded-xl px-3 py-1.5"); // OMB NavRow 皮随面板组撤
    expect(shellSrc).not.toContain('data-tour={`xlb-rail-${v.id}`}');
    expect(shellSrc).not.toContain('data-tour="xlb-rail-apps"');
    // 48px 竖排 rail 已撤（原 nav aria-label="视图导航"）
    expect(shellSrc).not.toContain('aria-label="视图导航"');
  });

  it("侧栏底用户行: OMB 卡片皮（SidebarProfileMenu min-h-[46px] rounded-xl + InitialsAvatar bg-raised 皮; 批 11: 撤 m-2 — OMB 皮无 margin, 5199 实测 mtop=0 行贴侧栏底）", () => {
    expect(shellSrc).toContain("data-xlb-user-row");
    expect(shellSrc).toContain("flex min-h-[46px] min-w-0 flex-1 items-center gap-3 rounded-xl px-3 py-2");
    expect(shellSrc).not.toContain('m-2 flex min-h-[46px]'); // 批 11: 旧 m-2 margin 撤（5199 对照）
    expect(shellSrc).toContain("rounded-full bg-raised font-medium text-ink-secondary");
  });

  it("顶行 ＋ 钮: 5199 OMB advanced 钮皮（size-8 rounded-md 透明 + Plus 17 strokeWidth 2; 批 11 迁移, 旧批 6 30px 圆 raised/50 撤）", () => {
    expect(menuSrc).toContain("size-8 shrink-0 items-center justify-center rounded-md");
    expect(menuSrc).toContain("<Plus size={17} strokeWidth={2} />");
    expect(menuSrc).not.toContain("size-[30px]");
    expect(menuSrc).not.toContain("rounded-full bg-raised/50");
    expect(menuSrc).not.toContain("size-[46px]");
  });

  it("main.tsx: 默认皮对齐 5199 = meadow（壳首访 → meadow; 有 OMB/壳痕迹 → 共享 readSkin 尊重 localStorage）", () => {
    expect(mainEntry).toContain('applySkin(hasPriorRun(store) ? readSkin() : "meadow")');
    expect(mainEntry).toContain('applySkin("meadow")'); // catch 兜底
  });
});

describe("xlb composer 卡 OMB 化（2026-10-27 loop 批 7: 5199 OMB composer card 皮）", () => {
  const shellSrc7 = src("./XlbShell.tsx");

  it("composer 卡皮: rounded-3xl bg-composer px-2 py-1.5 ring-1 ring-composer-ring（旧 10px 圆角 border 卡撤）", () => {
    expect(shellSrc7).toContain("rounded-3xl bg-composer px-2 py-1.5 ring-1 ring-composer-ring");
    expect(shellSrc7).not.toContain("borderRadius: 10");
  });

  it("composer textarea 皮: text-[15px] leading-6 max-h-[9rem] min-h-6 px-1 py-1 placeholder:text-ink-secondary（OMB mention-editor textarea 同款）", () => {
    expect(shellSrc7).toContain("max-h-[9rem] min-h-6 w-full flex-1 resize-none overflow-y-auto bg-transparent px-1 py-1 text-[15px] leading-6 placeholder:text-ink-secondary focus:outline-none");
  });
});

describe("xlb 跨天分隔线 OMB 化（2026-10-27 loop 批 8: 对齐 5199 实 DOM 居中分隔线 日期+时间）", () => {
  const dayDivider8 = src("./xlb-day-divider.tsx");

  it("dayLabel = 日期+时间（'M月D日周X HH:mm', 5199 '10月24日周六 16:45' 同款; 皮 py-3 text-center 13px 不变）", () => {
    expect(dayDivider8).toContain('String(d.getHours()).padStart(2, "0")');
    expect(dayDivider8).toContain('String(d.getMinutes()).padStart(2, "0")');
    expect(dayDivider8).toContain("py-3 text-center text-[13px] text-ink-secondary");
    expect(dayDivider8).toContain("export function dayKey");
  });
});

  // 批 8: OMB sidebar 顶行假红绿灯三圆点（顶层守卫, 用 shell 全源）
  it("侧栏顶行左端: OMB macOS 假红绿灯三圆点（#ff5f57/#febc2e/#28c840, size-3 圆, 纯装饰 aria-hidden; 壳无侧栏折叠后端不加图标钮）", () => {
    expect(shell).toContain('className="xlb-rail-dots"');
    expect(shell).toContain('bg-[#ff5f57]');
    expect(shell).toContain('bg-[#febc2e]');
    expect(shell).toContain('bg-[#28c840]');
  });

describe("xlb 「这次运行」步骤卡 OMB 化（2026-10-27 loop 批 9: 对齐 OMB VerifyCard 位置皮 w-[22rem] composer 上方右端）", () => {
  const stepsSrc9 = src("./ToolSteps.tsx");
  const shellSrc9 = src("./XlbShell.tsx");

  it("卡片宽 w-[22rem] max-w-full（OMB VerifyCard 同款; 旧消息列内联宽 max-w-[var(--chat-bubble-max)] 撤）", () => {
    expect(stepsSrc9).toContain("w-[22rem] max-w-full overflow-hidden rounded-2xl");
    expect(stepsSrc9).not.toContain("max-w-[var(--chat-bubble-max)]");
    expect(stepsSrc9).not.toContain('alignSelf: "flex-start"');
  });

  it("XlbShell: 步骤卡浮于 composer 上方右端（data-xlb-run-card wrapper 右对齐; 消息列旧内联单行渲染撤）", () => {
    expect(shellSrc9).toContain("data-xlb-run-card");
    expect(shellSrc9).toContain("justifyContent: \"flex-end\"");
    expect(shellSrc9).not.toContain("{steps.length > 0 && <ToolSteps steps={steps} source={stepsSource} />}");
  });
});

describe("壳状态修复（2026-10-28 loop: 前端逻辑 P1/P2 修复 — 源码级锁; P3 死逻辑/索引漂移/无条件吸底记案不动）", () => {
  it("P1-1: provider 行点选切模型走 /patch 落库（旧乐观 setActive 仅显示已撤, 顶栏 chip 与后端会话不再脱钩）", () => {
    expect(shell).toContain("await api.patch(target.id, { model: p.default_model })");
    expect(shell).not.toContain("setActive({ ...target, model: p.default_model })");
  });

  it("P1-2: 面板视图（编排/Pulse/模型）点「新会话」也回聊天视图（会话激活 ≠ 主区可见）（批 16 迁移: newSession 内加 bot 归属打标 + 模型绑定 /patch, 窗口 400 → 1400）", () => {
    expect(shell).toMatch(/const newSession = useCallback\(async \(\) => \{[\s\S]{0,1400}?setView\("chat"\)/);
  });

  it("P2-3: 发送 POST 失败回滚乐观 user 泡 + 输入框（假泡不再静默悬置, 下次 sync 覆盖时凭空消失）", () => {
    expect(shell).toContain("const prev = active;");
    // 2026-12-06 语义换防（附件支持合入后）: 回滚恢复 `input`（用户键入文本）而非 `text`
    // （text 已拼附件清单, 回滚会把附件 note 塞回输入框）; 附件经 setAttachments 单独还原
    expect(shell).toContain("setInput(input);");
    expect(shell).toContain("setAttachments(attachments);");
    expect(shell).toContain("setSessions((cur) => cur.map((s2) => (s2.id === sid ? prev : s2)));");
  });

  it("P2-4: sync busy 回弹受 reassertBusy 门控 — done/error 传 false（put(done)→finally 置 idle 竞态窗口不闪「运行中」）, 重连/5s 轮询默认 true", () => {
    expect(shell).toContain("async (sid: string, reassertBusy = true)");
    expect(shell).toContain('if (reassertBusy) setBusy(s.status === "running");');
    expect(shell).toContain("void sync(active.id, false);");
  });

  it("P2-5: stream_end 清 live 残影 + 对账服务端真值（断线窗口丢 done 时旧流式文本不再永久挂聊天列）", () => {
    expect(shell).toMatch(/stream_end[\s\S]{0,400}?setLive\(""\);/);
  });
});

describe("5199 样子对齐批 12（2026-10-28: 顶行 □/〰 装饰钮 + user 行拼图钮; 用户拍板样子 100% 对齐 5199, 覆盖批 8「不加」记案）", () => {
  const shell12 = src("./XlbShell.tsx");

  it("顶行 □/〰 钮: OMB advanced 钮皮（size-8 rounded-md 透明 + PanelLeftClose/Activity 17）; 2026-11-25 用户反馈「折叠+旁边钮没法用」→ 已接功能（□=折叠侧栏 sidebarCollapsed, 〰=子代理活动 activityOpen）", () => {
    // 折叠钮: 真按钮 + onClick 置 sidebarCollapsed=true
    expect(shell12).toContain("onClick={() => setSidebarCollapsed(true)}");
    expect(shell12).toContain("<PanelLeftClose size={17} />");
    // 活动钮: 真按钮 + onClick 切 activityOpen（与顶栏「活动」钮同一状态）
    expect(shell12).toContain("onClick={() => setActivityOpen((v) => !v)}");
    expect(shell12).toContain("<Activity size={17} strokeWidth={2} />");
    // 折叠态: 52px 竖条 + 展开钮（PanelLeftOpen）
    expect(shell12).toContain("width: sidebarCollapsed ? 52 : 320");
    expect(shell12).toContain("onClick={() => setSidebarCollapsed(false)}");
    expect(shell12).toContain("<PanelLeftOpen size={18} />");
    // 钮皮容器
    expect(shell12).toContain("flex items-center gap-0.5");
    // 旧的 aria-hidden 纯装饰 span 不许回来
    expect(shell12).not.toContain('<span aria-hidden="true" className="flex size-8 items-center justify-center rounded-md text-ink-secondary"><PanelLeftClose size={17} /></span>');
  });

  it("user 行拼图钮: OMB SidebarAppsButton 皮（46px rounded-xl Puzzle 18）+ 壳功能接线 = 真开 Apps 面板（与面板组 apps 行同源）", () => {
    expect(shell12).toContain("data-xlb-apps-edge");
    expect(shell12).toContain("flex size-[46px] shrink-0 items-center justify-center rounded-xl");
    expect(shell12).toMatch(/data-xlb-apps-edge[\s\S]{0,300}?aria-pressed=\{apps !== null\}/);
    expect(shell12).toMatch(/data-xlb-apps-edge[\s\S]{0,300}?setApps\(apps === null \? "plugins" : null\)/);
  });

  it("user 行容器 OMB Sidebar L2143 形（flex items-center gap-1 + marginTop 8 + 卡片 min-w-0 flex-1）", () => {
    expect(shell12).toContain('className="flex items-center gap-1" style={{ marginTop: 8 }}');
    expect(shell12).toContain('data-xlb-user-row className="flex min-h-[46px] min-w-0 flex-1 items-center');
  });
});

describe("5199/OMB 样子对齐批 14（2026-10-28: 小雷 bot 信息侧滑面板; 用户拍板「BOT 多 bot 体系先不做, 星舰 mascot 进面板, 只放壳目前有后端的项」）", () => {
  const shell14 = src("./XlbShell.tsx");
  const botPanel = src("./xlb-bot-panel.tsx");

  it("顶栏身份 pill 点开 bot 面板: data-xlb-bot-pill 按钮 + aria-expanded={botPanelOpen} 开合 + XlbBotPanel 渲染接线", () => {
    expect(shell14).toContain("data-xlb-bot-pill");
    expect(shell14).toMatch(/data-xlb-bot-pill[\s\S]{0,300}?aria-expanded=\{botPanelOpen\}/);
    expect(shell14).toMatch(/data-xlb-bot-pill[\s\S]{0,400}?setBotPanelOpen\(\(v\) => !v\)/);
    expect(shell14).toContain("<XlbBotPanel");
    expect(shell14).toMatch(/onPatch=\{\(req\) => void patchActive\(req\)\}/);
  });

  it("XlbBotPanel 皮: OMB bot-panel aside 皮（animate-panel-in 352 + role=dialog）+ 壳星舰 hero（XlbMaus 76）", () => {
    expect(botPanel).toContain("data-xlb-bot-panel");
    // 2026-12-10 用户拍板「不想让它做覆盖，分成三块区域」: 覆盖层 → 壳 flex 行静态第三列（语义换防, 测试未删）
    // OMB ActivityPanel/NotificationsPanel 同款 idiom: 桌面 static shrink-0, max-md 回落 absolute 覆盖
    expect(botPanel).toContain("animate-panel-in flex h-full w-[352px] max-w-full shrink-0 flex-col border-l border-hairline/40 bg-panel max-md:absolute max-md:inset-y-0 max-md:right-0 max-md:z-40");
    expect(botPanel).not.toContain("absolute inset-y-0 right-0 z-40 flex"); // 旧顶层覆盖层根类不许回来
    expect(botPanel).toContain('role="dialog"');
    expect(botPanel).toContain("size={76}");
    // 壳侧: XlbBotPanel 渲染在 flex 行内（第三列）—— 位于「2026-12-10 …第三列」记案注释之后
    expect(shell14).toMatch(/2026-12-10[\s\S]{0,400}?<XlbBotPanel/);
  });

  it("只上壳有后端项: 模型 /patch + 权限 auto_approve /patch + 扩展只读计数（listPlugins/listMcp/listTools）+ JS 编排 per-会话（workflowRuns/orchestrate, 批 15 加）; 系统提示词/技能/记忆 2026-11-24 起接真数据（botContext）", () => {
    expect(botPanel).toContain("onPatch({ model: m })");
    expect(botPanel).toContain("onPatch({ auto_approve: e.target.checked })");
    expect(botPanel).toContain("api.listPlugins(), api.listMcp(), api.listTools(),"); // 批 15 迁移: 旧 3 元组 → 5 元组（+ wf/orch 账本）
    // 批 16+（2026-11-24）: 三项接 GET /api/extensions/bot-context 真摘要, 撤「暂未开放」占位
    expect(botPanel).toContain("api.botContext()");
    expect(botPanel).toContain("botCtx.system_prompt.available");
    expect(botPanel).toContain("botCtx.skills.total");
    expect(botPanel).toContain("botCtx.memory.facts");
    expect(botPanel).toContain("系统与记忆");
  });

  it("Esc 关 + 跳转 Apps/工具视图时先关本面板（防双面板叠压, 壳 XlbShell 侧口径）", () => {
    expect(botPanel).toMatch(/e\.key === "Escape"[\s\S]{0,60}?onClose\(\)/);
    expect(shell14).toMatch(/onOpenApps=\{\(s\) => \{\s*setBotPanelOpen\(false\);\s*setApps\(s\);/);
    expect(shell14).toMatch(/onOpenToolsView=\{\(\) => \{\s*setBotPanelOpen\(false\);\s*setView\("tools"\);/);
  });
});

describe("5199/OMB 样子对齐批 15（2026-10-28: 侧栏只显示小雷 bot 行 + 其下对话, 面板 8 项收进 ＋ 菜单, bot 面板 OMB 四 tab（含 JS 编排 per-对话）", () => {
  const shell15 = src("./XlbShell.tsx");
  const botPanel15 = src("./xlb-bot-panel.tsx");

  it("侧栏撤面板组: 小雷 bot 行（OMB simpleRow 皮）+ 对话直接挂其下（常驻, 撤批 6 chat 门控）（批 16 迁移: 单行写死小雷 → allBots 列表; XlbMaus 36 → XlbBotAvatar; sessionsOpen 布尔 → expandedBotId 展开语义）", () => {
    // OMB Sidebar L1171-1179 simpleRow 皮: gap-2.5 py-2 pl-2 pr-3 + 选中 shadow
    expect(shell15).toContain("data-xlb-bot-row");
    // 批 16: onboarding 锚点留内置首行（i === 0 才挂 data-tour, user bot 行不抢锚）
    expect(shell15).toContain('data-tour={i === 0 ? "xlb-bot-row" : undefined}');
    expect(shell15).toContain("gap-2.5 rounded-xl py-2 pl-2 pr-3");
    // 2026-12-11: 侧栏只显示机器人行, 撤会话嵌套; className 简化, 移除 bg-raised shadow 条件类
    expect(shell15).toContain("hover:bg-raised/50");
    expect(shell15).not.toContain("shadow-[0_1px_2px_rgb(0_0_0/0.10)]");
    // 批 16: 头像位 OMB avatarSize simpleRow = 36px → 壳 XlbBotAvatar（内置 = XlbMaus 星舰, user bot = hue 渐变圆）
    expect(shell15).toMatch(/<XlbBotAvatar profile=\{b\} mode=\{busy \? "working" : "idle"\} size=\{36\}/);
    // 2026-12-11: bot 行换 XlbBotRow 组件（行体抽离）；点击 = openBotRecent(b.id)（回该 bot 最近会话, 非新建）
    // 旧「点行 toggle 展开对话」+ setExpandedBotId(b.id) 退役 → 语义换防为 openBotRecent
    expect(shell15).toContain("onOpen={() => openBotRecent(b.id)}");
    expect(shell15).toContain("openBotRecent");
    expect(shell15).toContain("setView(\"chat\");");
    // openBotRecent 内部: 有会话取最近一条 setActive, 无会话才 createSession 退路
    expect(shell15).toMatch(/const mine = sessionsForBot\(sessions, sessionBotMap, botId, aliveBotIds\);/);
    // bot 行不再有会话展开 toggle（aria-expanded 现仅用于 bot 面板开关 + 已归档机器人折叠区, 与 bot 行展开无关）
    expect(shell15).not.toContain("aria-expanded={expandedBotId");
    // 侧栏只显示机器人行：撤会话嵌套列表，expandedBotSessions 计算与 map 渲染已移除
    expect(shell15).not.toContain("expandedBotSessions");
    expect(shell15).not.toContain('{expandedBotId !== "" && ('); // 旧独立会话滚动块已撤
    expect(shell15).not.toContain('view === "chat" &&');
    expect(shell15).not.toContain("data-xlb-sessions-group");
    expect(shell15).not.toContain("data-xlb-panels-group");
  });

  it("open() 补 setView(\"chat\"): 面板视图下点对话行回 chat（P1-2 修复面）— 2026-12-11 会话嵌套撤除后侧栏无对话行, open/hideSession 回调随撤除（测试未删·语义换防）", () => {
    // 会话嵌套列表已撤（28936f20 侧栏只显示机器人）→ 驱动对话行点击的 open/hideSession 回调删除,
    // TS6133 死码清除; 原「点对话行回 chat」修复面随之不可达, 断言反转为回调不再存在
    expect(shell15).not.toContain("const open = useCallback");
    expect(shell15).not.toContain("const hideSession = useCallback");
  });

  it("＋ 菜单收面板 8 项: 7 视图项（chat 除外）+ Apps 项 + 新会话/命令面板; 锚点 xlb-menu-* + plaza 前分隔线; 触发钮 xlb-plus-menu", () => {
    expect(shell15).toContain('triggerDataTour="xlb-plus-menu"');
    expect(shell15).toContain('dataTour: "xlb-menu-apps"');
    expect(shell15).toContain("dataTour: `xlb-menu-${v.id}`");
    expect(shell15).toContain("VIEWS.filter((v) => v.id !== \"chat\")");
    expect(shell15).toContain("divider: v.id === \"plaza\"");
    expect(shell15).toContain("onSelect: () => setView(v.id)"); // 真接线开视图（非装饰）
  });

  it("bot 面板四 tab（OMB PanelShell tablist 皮）: 详情/扩展/JS 编排/设置; ＋ 菜单项/面板 tab 皆先关本面板再跳", () => {
    // OMB PanelShell L155-168 皮: role=tablist + pill 行
    expect(botPanel15).toContain("data-xlb-bot-tabs");
    expect(botPanel15).toContain('role="tablist"');
    expect(botPanel15).toContain("data-xlb-bot-tab={t.id}");
    expect(botPanel15).toContain("rounded-full px-[13px] py-1.5 text-[13.5px]");
    expect(botPanel15).toContain("bg-ink/[0.07] font-medium text-ink");
    // 四 tab 标签（OMB Details/Library/电脑/设置 的壳对应物, 只上壳有后端的）
    expect(botPanel15).toContain('{ id: "details", label: "详情" }');
    expect(botPanel15).toContain('{ id: "library", label: "扩展" }');
    expect(botPanel15).toContain('{ id: "wf", label: "JS 编排" }');
    expect(botPanel15).toContain('{ id: "settings", label: "设置" }');
    // 壳 XlbShell 接线: onOpenView 先关面板再 setView（同 onOpenApps/onOpenToolsView 口径）
    expect(shell15).toMatch(/onOpenView=\{\(v\) => \{\s*setBotPanelOpen\(false\);\s*setView\(v\);\s*\}\}/);
  });

  it("JS 编排 tab = per-对话口径: wf/orch 按 session_id 过滤 + 旧快照未归属灰组如实列 + 空态文案 + 跳全量画布", () => {
    expect(botPanel15).toContain("api.workflowRuns(10), api.orchestrate(10)");
    expect(botPanel15).toContain("const sid = active?.id ?? null;");
    expect(botPanel15).toContain("wfRuns.runs.filter((r) => r.session_id === sid)");
    // XlbWorkflowRun.session_id 可选 → 无归属旧快照不硬配, 灰组如实降级
    expect(botPanel15).toContain("未归属会话（旧快照 · 无 session_id）");
    // 空态（本对话还没有编排 / 未选会话）
    expect(botPanel15).toContain("本对话还没有 JS 编排运行");
    expect(botPanel15).toContain("未选择会话 —— JS 编排按对话归属");
    // 跳壳全量画布（WfView/DagView 全局口径保留, tab 内是 per-会话子集）
    expect(botPanel15).toContain("onOpenView(\"wf\")");
    expect(botPanel15).toContain("onOpenView(\"dag\")");
  });
});

describe("5199/OMB 样子对齐批 16（2026-10-29: 壳侧 bot 档案体系（方案 A · 创造机器人）— 侧栏 bot 列表 + ＋ 菜单新建 + 对话按 bot 归属 + 面板档案编辑/删除; 壳侧 localStorage, 后端零改动", () => {
  const shell16 = src("./XlbShell.tsx");
  const botPanel16 = src("./xlb-bot-panel.tsx");
  const botProfiles16 = src("./xlb-bot-profiles.tsx");

  it("壳侧 bot 档案数据层: xlb-bots-v1（user bots）+ xlb-session-bot-v1（会话→bot mapping）双 localStorage 键; 内置小雷 XLB_BUILTIN_BOT 不落 LS", () => {
    expect(botProfiles16).toContain('export const BOTS_LS_KEY = "xlb-bots-v1";');
    expect(botProfiles16).toContain('export const SESSION_BOT_LS_KEY = "xlb-session-bot-v1";');
    expect(botProfiles16).toContain('id: "xlb"');
    // 壳侧接线: lazy 读档（损坏/缺席 → 空档, 不抛）
    expect(shell16).toContain("loadUserBots()");
    expect(shell16).toContain("loadSessionBotMap()");
    expect(shell16).toContain("saveUserBots(");
    expect(shell16).toContain("saveSessionBotMap(");
  });

  it("侧栏 bot 区 = bot 列表（内置小雷 + user bots）: allBots.map + sessionsForBot 归属计数, 不假挂; 2026-12-10 拍板「侧栏只显示机器人」— 行不再 toggle 展开会话列表（会话历史走 Search History 工具）, 2026-12-11 点行 = openBotRecent(b.id)（回该 bot 最近会话, 非新建）", () => {
    expect(shell16).toContain("allBots.map((b, i) => {");
    // 2026-11-25 迁移（语义换防）: 计数源 sessions → visibleList（隐藏会话不计入 bot 名下对话数;
    // visibleSessions 纯函数 = 未隐藏或该会话正是 active, 过滤只在壳侧, GET 仍全量）
    expect(shell16).toContain("const count = sessionsForBot(visibleList, sessionBotMap, b.id, aliveBotIds).length;");
    expect(shell16).toContain("const visibleList = useMemo(() => visibleSessions(sessions, active?.id ?? null), [sessions, active]);");
    // 2026-12-11 迁移（语义换防）: bot 行换 XlbBotRow（行体抽离 + 行尾 ⋯ 菜单删 bot）;
    // 点击 = openBotRecent(b.id)（回该 bot 最近一条会话, 名下无会话才退路新建）
    expect(shell16).toContain("onOpen={() => openBotRecent(b.id)}");
    expect(shell16).toContain("XlbBotRow");
    expect(shell16).toContain("openBotRecent");
    expect(shell16).not.toContain("expandedBotSessions.map");
    // 空态话术（chat 主列; 旧「sq ? 没有匹配的会话 : 还没有会话」随搜索框一起退役）
    expect(shell16).toContain("还没有会话，先开一个吧");
  });

  it("会话归属 mapping: 新会话打 tagSessionForBot（内置桶 = 不写 key）+ 模型/bot 绑定对新会话真 /patch（失败降级, 会话保留）", () => {
    expect(shell16).toContain("const next = tagSessionForBot(cur, s.id, ownerBotId);");
    // 批 17 B1 (2026-10-30): 模型 + bot 绑定合并为一次 patch（patchPayload; 空则跳过）
    // bot 语义: user bot → 传 profile.id; 内置小雷桶 → 不传（后端归小雷桶）
    expect(shell16).toContain("const patchPayload: { model?: string; bot?: string } = {};");
    expect(shell16).toMatch(/if \(profile\?\.model\) patchPayload\.model = profile\.model;/);
    expect(shell16).toMatch(/if \(botLabel\) patchPayload\.bot = botLabel;/);
    expect(shell16).toMatch(/Object\.keys\(patchPayload\)\.length > 0[\s\S]{0,100}?api\.patch\(s\.id, patchPayload\)/);
    // createSession 分支（dispatchProvider）同口径打标
    expect(shell16).toContain("const ownerBotId = expandedBotId !== \"\" ? expandedBotId : XLB_BUILTIN_BOT.id;");
  });

  it("批 17b 存量回填（遗留项 2）: 按 session id 集合补发, 滚动分页新会话也补（不再一次性 ref）", () => {
    // 旧版 botBackfilled ref 只补首屏一轮, 分页加载的新会话不补。
    // 改为 botBackfilledSet（Set<string>）逐条判定, 已补过的跳过, 新会话补发。
    expect(shell16).toContain("const botBackfilledSet = useRef<Set<string>>(new Set());");
    expect(shell16).toContain("if (seen.has(s.id)) return;");
    expect(shell16).toContain("seen.add(s.id);");
    // 依赖是 sessions（每次变化含分页追加）, 不再是 sessions.length 一次性
    expect(shell16).toMatch(/\}\, \[sessions, api, userBots\]\);/);
    // 一次性 botBackfilled ref 已撤（批 17b 撤 ref, 换集合）
    expect(shell16).not.toContain("const botBackfilled = useRef(false);");
  });

  it("＋ 菜单「新建机器人」项: Bot icon + xlb-menu-new-bot 锚 + 真开 XlbNewBotDialog（非装饰; 2026-12-10 P0 迁移: createBot 后端档案家为主, 壳侧 localStorage 降镜像）", () => {
    expect(shell16).toContain('dataTour: "xlb-menu-new-bot"');
    expect(shell16).toContain("onSelect: () => setNewBotOpen(true)");
    expect(shell16).toContain("<XlbNewBotDialog");
    expect(shell16).toContain("onCreate={(input) => createBot(input)}");
    // 2026-12-10 P0 迁移（语义换防）: 旧断言 `const profile = createBotProfile(input);`（纯壳侧）→
    // 后端档案家 /api/bots 为主（行 id 回写壳档案）, API 不可达才回落壳侧 createBotProfile（synced:false）
    expect(shell16).toContain("const row = await api.createBot({");
    expect(shell16).toContain("profile = { ...createBotProfile(input), synced: false };");
    expect(shell16).toContain("saveUserBots(next);");
    expect(shell16).toContain("setExpandedBotId(profile.id);");
  });

  it("2026-11-25 已归档机器人侧栏区接线（晚版 modal→常驻行）: 可折叠 + N=0 整区不显 + XlbArchivedBotRow 行", () => {
    expect(shell16).toContain("已归档机器人 ({archivedBots.length})");
    expect(shell16).toContain("const [archivedBotsSectionOpen, setArchivedBotsSectionOpen] = useState(true);");
    expect(shell16).toContain("aria-expanded={archivedBotsSectionOpen}");
    expect(shell16).toContain("{archivedBots.length > 0 && (");
    expect(shell16).toContain("<XlbArchivedBotRow");
    expect(shell16).not.toContain("XlbArchivedBotsDialog");
  });

  it("可折叠区守卫（2026-11-25 已隐藏会话区 → 2026-12-11 语义换防为「已归档机器人」区）: 头部整行 = toggle 钮（aria-expanded + chevron）, 收拢后只剩头部行（默认展开, 用户可点掉省位）; 旧隐藏会话已并入 visibleSessions 过滤, 侧栏唯一可折叠区 = 已归档机器人", () => {
    expect(shell16).toContain("const [archivedBotsSectionOpen, setArchivedBotsSectionOpen] = useState(true);");
    expect(shell16).toContain("data-xlb-archived-bots-toggle");
    expect(shell16).toContain("aria-expanded={archivedBotsSectionOpen}");
    expect(shell16).toContain("onClick={() => setArchivedBotsSectionOpen((v) => !v)}");
    // 行清单挂在 open 条件下（收拢 = 只剩头部一行 + 计数, 不占侧栏）
    expect(shell16).toContain("{archivedBotsSectionOpen &&");
    // chevron 随态翻（展开 ▼ / 收拢 ▶）
    expect(shell16).toContain("archivedBotsSectionOpen ? (");
    expect(shell16).toContain('<ChevronRight size={12} aria-hidden="true" className="ml-auto text-ink-tertiary" />');
  });

  it("active 会话归属 bot 派生（activeOwnerBot）: 未打标 / 指向已删 bot → 回落内置小雷; 顶栏 pill + bot 面板跟着它走", () => {
    expect(shell16).toContain("const activeOwnerBot = (() => {");
    // 2026-11-25 迁移（语义换防）: 计数源 sessions → visibleList（隐藏不计入「归属对话」）
    expect(shell16).toContain("const ownedSessionCount = sessionsForBot(visibleList, sessionBotMap, activeOwnerBot.id, aliveBotIds).length;");
    // 面板挂载: bot/ownedCount/onUpdateBot/onArchiveBot 全接（内置只读分支在面板侧, 壳照常传）
    expect(shell16).toContain("bot={activeOwnerBot}");
    expect(shell16).toContain("ownedCount={ownedSessionCount}");
    expect(shell16).toContain("onUpdateBot={(patch) => updateBot(activeOwnerBot.id, patch)}");
    // 2026-11-25 迁移: onDeleteBot/deleteBot → onArchiveBot/archiveBot（「删 bot」= 归档可恢复,
    // 档案移进 xlb-archived-bots-v1; 名下会话经 sessionBotMap 不清 + sessionsForBot 自动回落小雷桶）
    expect(shell16).toContain("onArchiveBot={() => archiveBot(activeOwnerBot.id)}");
    // archiveBot: 摘出 userBots + 追加归档档案 + 展开位回内置（deleteBot 已撤）
    expect(shell16).toContain("setExpandedBotId((cur) => (cur === botId ? XLB_BUILTIN_BOT.id : cur));");
    expect(shell16).not.toContain("onDeleteBot");
  });

  it("bot 面板档案面: 内置小雷档案家真数据区（2026-12-10 P0 迁移: 旧「内置 · 只读」stub 退役 → /api/bots 真档案 + MEMORY.md 编辑 + 云电脑面）+ user bot 档案编辑（BotProfileEditor: Save pill / 即点即存）+ 两步确认删除（OMB ArchivedBotsPanel 皮）; user bot 灰注「档案 · 执行层不读」如实（BotProfileEditor 保留口径）", () => {
    expect(botPanel16).toContain("<XlbBotAvatar profile={bot} size={76}");
    expect(botPanel16).toContain('Row label="归属对话" value={`');
    // 2026-12-10 P0 迁移（语义换防）: 旧「bot 档案（内置 · 只读）」+「＋ 菜单 → 新建机器人」hint 退役
    // → 内置区接后端档案家真数据（/api/bots xlb）+ 长期记忆编辑（MEMORY.md）+ 执行环境（云电脑）行
    expect(botPanel16).toContain("bot 档案（内置 · 档案家）");
    expect(botPanel16).toContain("档案存后端档案家（~/.xiaolei/bots/xlb.json");
    expect(botPanel16).toContain("data-xlb-bot-memory");
    expect(botPanel16).toContain('label="执行环境（云电脑）"');
    // 2026-12-10 P1: 内置档案编辑面（soul/权限/模型 → api.patchBot("xlb") 档案家; key 随 arch 刷新复位草稿）
    expect(botPanel16).toContain("<BuiltinProfileEditor");
    expect(botPanel16).toContain("data-xlb-bot-builtin-save");
    // 2026-12-11 P1+（语义换防）: 放行集编辑面并入同 pill 保存（alwaysAllow 随档案 PATCH）
    expect(botPanel16).toContain(".patchBot(bot.id, { soul, permission: perm, model, alwaysAllow: allow })");
    expect(botPanel16).toContain("data-xlb-bot-allowlist");
    expect(botPanel16).toContain("<BotProfileEditor key={bot.id} bot={bot} onSave={onUpdateBot} />");
    expect(botPanel16).toContain("data-xlb-bot-save=\"name\"");
    expect(botPanel16).toContain("data-xlb-bot-save=\"model\"");
    expect(botPanel16).toContain("data-xlb-bot-save=\"prompt\"");
    expect(botPanel16).toContain("data-xlb-bot-delete");
    expect(botPanel16).toContain("data-xlb-bot-delete-confirm");
    expect(botPanel16).toContain("它名下的会话会回落小雷桶");
    // 灰注口径（BotProfileEditor user 区保留）: 档案字段执行层注入（soul）+ 权限映射 P1; 模型绑定例外（真 /patch）
    expect(botPanel16).toContain("档案 · 执行层不读");
  });

  it("XlbNewBotDialog（OMB CompanionNewBotDialog 皮）: data-xlb-new-bot-dialog + 头像图片选择器 + 权限三选 + 名字空时创建置灰; createBotProfile id = bot_时间戳_随机", () => {
    expect(botProfiles16).toContain("data-xlb-new-bot-dialog");
    expect(botProfiles16).toContain('role="dialog"');
    expect(botProfiles16).toContain("data-xlb-bot-avatar-option");
    expect(botProfiles16).toContain("data-xlb-bot-perm");
    expect(botProfiles16).toContain("data-xlb-new-bot-create");
    expect(botProfiles16).toContain("disabled={!nameOk}");
    expect(botProfiles16).toContain('id: "xlb"');
    expect(botProfiles16).toMatch(/bot_\$\{now\.toString\(36\)\}_\$\{Math\.floor\(/);
  });
});

describe("2026-10-31 BOT 大圈侧栏改版（用户拍板「会话/群 顶部菜单点不到」）: ＋ 菜单「会话」项补回（批 15 撤除后语义换防, 测试未删）", () => {
  const shell31 = src("./XlbShell.tsx");

  it("「会话」项单列回 ＋ 菜单: MessagesSquare icon + xlb-menu-sessions 锚 + 真接线（回 chat 视图 + 展开内置小雷行看嵌套会话）", () => {
    expect(shell31).toContain('key: "sessions"');
    expect(shell31).toContain('label: "会话"');
    expect(shell31).toContain("MessagesSquare");
    expect(shell31).toContain('dataTour: "xlb-menu-sessions"');
    expect(shell31).toMatch(/setView\("chat"\);\s*setExpandedBotId\(XLB_BUILTIN_BOT\.id\);/);
    // 批 15 语义换防注记仍在（撤除 → 2026-10-31 补回）
    expect(shell31).toContain("2026-10-31 语义换防");
  });

  it("「群」项仍在 ＋ 菜单（视图组内, dataTour xlb-menu-group）; 侧栏「群」区独立保留（2026-12-11 会话嵌套已撤）", () => {
    expect(shell31).toContain('label: "群"');
    expect(shell31).toContain('dataTour: `xlb-menu-${v.id}`');
    expect(shell31).toContain("data-xlb-group-row");
    expect(shell31).toContain("data-xlb-new-group");
    // 2026-12-11 侧栏只显示机器人行: 会话嵌套 bot 行入口已撤（expandedBotSessions 计算+map 渲染移除, 28936f20）,
    // 「群」区独立保留 → 断言反转为嵌套渲染不再存在（测试未删·语义换防）
    expect(shell31).not.toContain("expandedBotSessions.map((s) => (");
  });
});
