import { readFileSync, existsSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * UI 快捷命令（`/` 弹菜单 + headless 分派, 2026-10-25）前端接线守卫。
 *
 * 背景: 聊天输入框敲 `/` 没有任何提示（用户截图报 bug）→ 做了 picker:
 * 输入 `/` 且不含空格时, 在输入框上方按前缀过滤渲染后端菜单
 * （数据源 GET /api/extensions/ui-commands, 后端 UI_COMMANDS 单源）;
 * 点选 / Enter / Tab 填入 `/name `, Escape 清空, 方向键循环高亮;
 * 发送时 `/cmd` 形式带 slash=true → 后端 headless 分派不进 LLM 引擎。
 *
 * 源码级守卫（与 xlb-shell-preview-entry.test.ts 同惯例, 不重渲染整个 shell）:
 * picker 三段接线（菜单拉取 / 候选过滤 / 键位）+ api 契约 + 构建产物在位。
 */
const here = dirname(fileURLToPath(import.meta.url));
const read = (rel: string) => readFileSync(join(here, rel), "utf8");

describe("XlbShell `/` 快捷命令弹菜单", () => {
  it("菜单数据来自后端单源端点（listCommands → /api/extensions/ui-commands）", () => {
    const shell = read("XlbShell.tsx");
    expect(shell).toContain("api.listCommands().then((d) => setCmds(d.commands || []))");
    const api = read("xlb-api.ts");
    expect(api).toContain('"/api/extensions/ui-commands"');
    // 端点不许回到 /sessions 段（会被 /sessions/{sid} 路由吞掉, 后端实测 404）
    expect(api).not.toContain("/api/sessions/commands");
  });

  it("候选过滤: 输入 `/` 前缀且不含空格才出菜单, busy/失活不出", () => {
    const shell = read("XlbShell.tsx");
    expect(shell).toContain('input.startsWith("/") && !input.includes(" ")');
    expect(shell).toContain('active && !busy');
  });

  it("键位全集: ArrowUp/Down 循环, Tab/Enter 选中填入, Escape 清空", () => {
    const shell = read("XlbShell.tsx");
    expect(shell).toContain('"ArrowDown"');
    expect(shell).toContain('"ArrowUp"');
    expect(shell).toContain('"Tab"');
    expect(shell).toContain('"Escape"');
    // 选中后填入 `/name `（尾部空格 → 后续输入自然退出候选态）
    expect(shell).toMatch(/setInput\(`\/\$\{slashCands\[cmdHi\]\.name\} `\)/);
    expect(shell).toContain('data-testid="slash-pick"');
  });

  it("发送时 /cmd 形式带 slash 标记（后端 headless 分派门）", () => {
    const shell = read("XlbShell.tsx");
    expect(shell).toContain("api.sendChat(sid, text, /^\\s*\\//.test(text))");
    const api = read("xlb-api.ts");
    // sendChat 三参签名 + body 带 slash（旧客户端不传 = false, 行为不变）
    expect(api).toMatch(/sendChat: \(sid: string, message: string, slash = false\)/);
    expect(api).toContain("JSON.stringify({ message, slash } satisfies XlbChatReq)");
  });

  it("构建产物含 picker 接线（dist 缺失时跳过, 不硬卡构建流程）", () => {
    const assetsDir = join(here, "../../dist/assets");
    if (!existsSync(assetsDir)) return;
    const js = readdirSync(assetsDir)
      .filter((f) => f.endsWith(".js"))
      .map((f) => readFileSync(join(assetsDir, f), "utf8"))
      .join("\n");
    expect(js).toContain("/api/extensions/ui-commands"); // 菜单端点进产物
  });
});

/**
 * `@` bot 快挑（2026-12-12, OMB @-mention 体验对齐）: 输入末尾 @ token 未闭合
 * （@ 后还没打空格）→ 输入框上方按名字前缀弹 bot 胶囊（同 / 快挑皮）;
 * 数据源 = GET /api/bots 滤「非归档/非内置」—— 与服务端 parse_bot_mention
 * （handoff_bot_candidates）同一路由口径, 壳侧 localStorage roster 不作路由源。
 * Enter/Tab 填入 "@name "（空格闭合 → 发送后服务端 @ 路由定向派活 + 结果私回本会话）;
 * 严格档案（permission=ask）胶囊带「严格」accent 标, 提示其 alwaysAllow 规矩在线。
 */
describe("XlbShell `@` bot 快挑（派活入口）", () => {
  it("bot 名单来自服务端档案端点（listBots → /api/bots, 滤归档/内置）", () => {
    const shell = read("XlbShell.tsx");
    // 拉取 + 过滤单一来源: 与 handoff_bot_candidates（非归档/非内置）同口径
    expect(shell).toContain("api\n      .listBots()");
    expect(shell).toContain("!b.archived && !b.builtin");
    const api = read("xlb-api.ts");
    expect(api).toContain('listBots: () => json<XlbBots>("/api/bots")');
  });

  it("候选门槛: 末尾 @ token 未闭合才出菜单（@ 后无空格）, busy/失活不出", () => {
    const shell = read("XlbShell.tsx");
    expect(shell).toContain('input.match(/@([^\\s@]*)$/)');
    expect(shell).toContain("const openMention = active && !busy ? input.match(/@([^\\s@]*)$/) : null;");
    // 名字前缀过滤（大小写不敏感）+ 上限 8 防屏爆
    expect(shell).toContain("b.name.toLowerCase().startsWith(openMention[1].toLowerCase())");
    expect(shell).toContain(".slice(0, 8)");
  });

  it("键位全集: ArrowUp/Down 循环 botHi, Tab/Enter 填入, Escape 剥掉未闭合 token", () => {
    const shell = read("XlbShell.tsx");
    expect(shell).toContain('if (mentionCands.length > 0) {');
    expect(shell).toMatch(/e\.key === "ArrowDown"\) \{ e\.preventDefault\(\); setBotHi\(\(h\) => \(h \+ 1\) % mentionCands\.length\)/);
    expect(shell).toMatch(/e\.key === "ArrowUp"\) \{ e\.preventDefault\(\); setBotHi\(\(h\) => \(h - 1 \+ mentionCands\.length\) % mentionCands\.length\)/);
    expect(shell).toContain("if (e.key === \"Tab\") { e.preventDefault(); applyMention(mentionCands[0].name); return; }");
    // Enter 填高亮项（botHi 越界钳到末位）, 与 / 快挑 Enter→cmdHi 同款语义
    expect(shell).toContain("if (e.key === \"Enter\" && !e.shiftKey) { e.preventDefault(); applyMention(mentionCands[Math.min(botHi, mentionCands.length - 1)].name); return; }");
    // Escape = 剥掉末尾未闭合 @ token（不是清空整框 —— 那是 / 快挑的语义, 句中 @ 不能连坐）
    expect(shell).toContain('if (e.key === "Escape") { e.preventDefault(); if (openMention) setInput(input.slice(0, input.length - openMention[0].length)); return; }');
  });

  it("胶囊皮同 / 快挑: mention-pick 容器 + @name 填入（空格闭合 token）+ 严格档案 accent 标", () => {
    const shell = read("XlbShell.tsx");
    expect(shell).toContain('data-testid="mention-pick"');
    expect(shell).toContain('setInput(input.slice(0, input.length - openMention[0].length) + `@${name} `)');
    // 点选胶囊必须 preventDefault 保住 textarea 焦点（方向键接力不断）
    expect(shell).toContain("onMouseDown={(e) => e.preventDefault()}");
    // 严格规矩（permission=ask → 派活子代理走 bot_policy_gate 放行集门）要有可见标
    expect(shell).toContain('b.permission === "ask" && <span style={{ color: "var(--color-accent)" }}> 严格</span>');
  });

  it("构建产物含 mention-pick 接线（dist 缺失时跳过, 不硬卡构建流程）", () => {
    const assetsDir = join(here, "../../dist/assets");
    if (!existsSync(assetsDir)) return;
    const js = readdirSync(assetsDir)
      .filter((f) => f.endsWith(".js"))
      .map((f) => readFileSync(join(assetsDir, f), "utf8"))
      .join("\n");
    expect(js).toContain("mention-pick");
    expect(js).toContain('/api/bots');
  });
});
