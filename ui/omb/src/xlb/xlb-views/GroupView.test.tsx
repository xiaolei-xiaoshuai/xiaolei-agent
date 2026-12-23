import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { GroupView, messageSegments, mostRecentSession, speakerLabel } from "./GroupView";
import type { XlbGroup, XlbGroupDetail, XlbGroupMessage, XlbSession, XlbSessionApi } from "../xlb-api";
import { type GroupMemberRef } from "../group-mentions";
import { XLB_BUILTIN_BOT, sessionsForBot } from "../xlb-bot-profiles";

/**
 * GroupView 群视图守卫（BOT 大圈 P0 T2）：
 * 纯函数直测（说话人标签 / @ 高亮切段）+ 静态渲染锁（空态 / 加载态）+
 * XlbShell 接线字符串守卫（ViewId "group" + <GroupView 渲染行 + listGroups 取数）。
 * 测试口径同 WfView.test.tsx：纯函数 + renderToStaticMarkup + 源文件字符串，不上 jsdom。
 */
const MEMBERS: GroupMemberRef[] = [
  { id: "s-ada", name: "ada" },
  { id: "s-xg", name: "xiaogou" },
];

const mkMsg = (m: Partial<Omit<XlbGroupMessage, "seq">>): XlbGroupMessage =>
  ({ ts: 1750000000, role: "bot", text: "", seq: 1, ...m });

const mkGroup = (g: Partial<XlbGroup>): XlbGroup =>
  ({ gid: "g1", name: "大圈", member_sids: ["s-ada", "s-xg"], lead_sid: "s-ada", ...g });

const mkSession = (s: Partial<XlbSession>): XlbSession => ({
  id: "c4c9d8c6ab",
  messages: [],
  model: "default",
  auto_approve: false,
  status: "idle",
  created: 1750000000,
  ...s,
});

function fakeApi(detail: XlbGroupDetail): XlbSessionApi {
  // 静态渲染不触 effect，api 仅满足 props 类型；getGroup 返回已备好的 detail
  return {
    getGroup: async () => detail,
  } as unknown as XlbSessionApi;
}

describe("speakerLabel（user→你；bot→成员名（sid 兜底））", () => {
  it("user 消息固定「你」", () => {
    expect(speakerLabel(mkMsg({ role: "user", from_sid: "human" }), MEMBERS)).toBe("你");
  });
  it("bot 消息取成员显示名", () => {
    expect(speakerLabel(mkMsg({ from_sid: "s-ada" }), MEMBERS)).toBe("ada");
  });
  it("成员表查不到 → sid 兜底；空 sid → bot", () => {
    expect(speakerLabel(mkMsg({ from_sid: "s-unknown" }), MEMBERS)).toBe("s-unknown");
    expect(speakerLabel(mkMsg({}), MEMBERS)).toBe("bot");
  });
});

describe("messageSegments（@ 高亮切段，规则同源 group-mentions）", () => {
  it("命中成员 → span 段标记 mention，前后原文段不动", () => {
    const segs = messageSegments("@ada 跑一下 @xiaogou", MEMBERS);
    expect(segs).toEqual([
      { text: "@ada", mention: true, target: "s-ada" },
      { text: " 跑一下 ", mention: false },
      { text: "@xiaogou", mention: true, target: "s-xg" },
    ]);
  });
  it("URL 里 @ 不高亮", () => {
    const segs = messageSegments("看下 https://x.com/@ada", MEMBERS);
    expect(segs.map((s) => s.mention)).toEqual([false]);
    expect(segs[0]!.text).toBe("看下 https://x.com/@ada");
  });
  it("无 @ → 单段原文", () => {
    expect(messageSegments("随便聊聊", MEMBERS)).toEqual([{ text: "随便聊聊", mention: false }]);
  });
});

/** 运行时字段 `updated`（XlbSession 静态类型没有，运行时后端带上）—— 测试用注入器 */
function withUpdated(s: XlbSession, ts: number): XlbSession {
  (s as { updated?: number }).updated = ts;
  return s;
}

describe("mostRecentSession（bot 名下取最活跃会话当建群成员 sid）", () => {
  it("updated 最大者优先（缺省回落 created）", () => {
    const a = withUpdated(mkSession({ id: "a", created: 1 }), 90);
    const b = withUpdated(mkSession({ id: "b", created: 80 }), 10);
    const c = mkSession({ id: "c", created: 30 }); // 无 updated → 用 created
    expect(mostRecentSession([a, b, c])?.id).toBe("a");
    expect(mostRecentSession([b, c])?.id).toBe("c");
  });
  it("空列表 → null", () => {
    expect(mostRecentSession([])).toBeNull();
  });
});

describe("建群 bot 归属口径 = 壳侧栏 sessionsForBot（同源不重写）", () => {
  it("user bot 只认 map 打标；内置小雷吃未打标 + 已删 bot 残留", () => {
    const aliveIds = [XLB_BUILTIN_BOT.id, "bot_x"];
    const sessions = [
      mkSession({ id: "s1" }),
      withUpdated(mkSession({ id: "s2" }), 5),
      withUpdated(mkSession({ id: "s3" }), 9),
    ];
    const map = { s2: "bot_x", s3: "bot_deleted" }; // s3 指向已删 bot → 回落小雷桶
    expect(sessionsForBot(sessions, map, "bot_x", aliveIds).map((s) => s.id)).toEqual(["s2"]);
    expect(sessionsForBot(sessions, map, XLB_BUILTIN_BOT.id, aliveIds).map((s) => s.id)).toEqual(["s1", "s3"]);
  });
});

describe("GroupView 静态渲染", () => {
  it("loading → LoadingCards 骨架占位（不含群卡片）", () => {
    const detail: XlbGroupDetail = { ...mkGroup({}), messages: [] };
    const html = renderToStaticMarkup(createElement(GroupView, { groups: [mkGroup({})], loading: true, api: fakeApi(detail), bots: [], sessionBotMap: {} }));
    expect(html).toContain("xlb-skel"); // 骨架 shimmer 占位
    expect(html).not.toContain("大圈");
  });
  it("无群 + 无 note → 空态文案 + 「新建群」入口（成员勾选建群，不再指路 POST）", () => {
    const html = renderToStaticMarkup(
      createElement(GroupView, { groups: [], loading: false, api: fakeApi({ ...mkGroup({}), messages: [] }), bots: [], sessionBotMap: {} }),
    );
    expect(html).toContain("暂无群");
    expect(html).toContain("新建群");
  });
  it("无群 + 有 note → note 顶替默认指路（loadView 薄路由降级口径），新建群入口仍在", () => {
    const html = renderToStaticMarkup(
      createElement(GroupView, { groups: [], loading: false, note: "后端 500", api: fakeApi({ ...mkGroup({}), messages: [] }), bots: [], sessionBotMap: {} }),
    );
    expect(html).toContain("暂无群");
    expect(html).toContain("后端 500");
    expect(html).not.toContain("勾选你旁边的机器人拉进来"); // note 顶替默认指路
    expect(html).toContain("新建群");
  });
});

describe("建群 / 删群 接线（源文件字符串守卫）", () => {
  it("GroupView 按机器人勾选建群：createGroup/deleteGroup + 归属口径 sessionsForBot + 无会话自动开", () => {
    const src = readFileSync("src/xlb/xlb-views/GroupView.tsx", "utf-8");
    expect(src).toContain("api.createGroup(");
    expect(src).toContain("api.deleteGroup(");
    expect(src).toContain(".listSessions()");
    expect(src).toContain("sessionsForBot("); // 成员解析 = 壳侧栏归属口径，不另写一套
    expect(src).toContain("api.createSession("); // bot 名下无会话 → 自动开一个
    expect(src).toContain("api.patch("); // 新开的会话打上 bot 归属
    expect(src).toContain("saveSessionBotMap(");
    expect(src).toContain("armDel"); // 删群两段式：误点一次不会删
    expect(src).toContain("setPicked(first ? [first.id] : [])"); // 开表单默认勾第一个 bot，不用手动找勾选框
    expect(src).toContain("先填群名"); // 创建键禁用时给原因，不再「点了没反应」
  });
  it("群搬侧栏（2026-10-31 用户拍板）: GroupView 收壳侧栏跳转/新建三键 selectedGid/onSelectGid/createNonce", () => {
    const src = readFileSync("src/xlb/xlb-views/GroupView.tsx", "utf-8");
    expect(src).toContain("selectedGid"); // 侧栏点群行 → 视图内跳该群
    expect(src).toContain("onSelectGid"); // 视图内点选/建群 → 回同步侧栏高亮
    expect(src).toContain("createNonce"); // 侧栏「＋」→ 自动开建群表单（nonce 防重复开）
    expect(src).toContain("useState<string>(selectedGid ?? \"\")"); // 初始选中跟随侧栏
  });
  it("视图内并排群卡片列撤除（2026-10-31「这旁边这个就不要了。直接显示对话就可以了」）: 选群走侧栏群区, 视图直显消息流", () => {
    const src = readFileSync("src/xlb/xlb-views/GroupView.tsx", "utf-8");
    expect(src).not.toContain("width: 200, flexShrink: 0"); // 左侧 200px 群卡片列没了
    expect(src).not.toContain("2px solid var(--color-accent)"); // 卡片选中描边没了（群选择统一在侧栏）
    expect(src).toContain("选群看侧栏「群」区"); // 头行 meta 指路侧栏选群
    expect(src).toContain("groups.find((g) => g.gid === gid)?.name ?? gid"); // 头行群名兜底用 groups 查（detail 未到时）
  });
  it("xlb-api 暴露 createGroup（POST /api/groups）+ deleteGroup（DELETE）", () => {
    const src = readFileSync("src/xlb/xlb-api.ts", "utf-8");
    expect(src).toContain('json<XlbGroup>("/api/groups", { method: "POST"');
    expect(src).toContain('method: "DELETE"');
    expect(src).toContain("XlbGroupCreateReq");
  });
});

describe("XlbShell 接线（源文件字符串守卫）", () => {
  it("ViewId group + GroupView 渲染行 + listGroups 取数三处齐", () => {
    const src = readFileSync("src/xlb/XlbShell.tsx", "utf-8"); // CWD 相对（vitest 在 ui/omb 根跑）
    expect(src).toMatch(/"dag" \| "wf" \| "group"/);
    expect(src).toMatch(/<GroupView[^>]*groups=\{groups\}/);
    expect(src).toContain("api.listGroups()");
    expect(src).toContain('label: "群"');
    expect(src).toContain("onGroupsChanged={setGroups}"); // 建/删群后父组件列表即时刷新
    expect(src).toContain("bots={allBots}"); // 建群成员 = 侧栏机器人档案（内置小雷 + userBots）
  });
  it("群区挂侧栏（2026-10-31「上面是机器人，下面是群聊」）: 侧栏群行 + 新建键 + 壳级取数 + 三键透传", () => {
    const src = readFileSync("src/xlb/XlbShell.tsx", "utf-8");
    expect(src).toContain("data-xlb-group-row"); // 侧栏群行（bot 行下方）
    expect(src).toContain("data-xlb-new-group"); // 侧栏「＋ 新建群」键
    expect(src).toContain("api.listGroups()"); // 首屏 refresh 拉群（壳级数据源）
    expect(src).toContain("selectedGid={groupSel}"); // 点侧栏群行 → 群视图跳该群
    expect(src).toContain("onSelectGid={setGroupSel}"); // 视图内点选回同步侧栏高亮
    expect(src).toContain("createNonce={groupCreateNonce}"); // 侧栏「＋」自动开建群表单
  });
  it("会话嵌套每个 bot 行下（2026-10-31「会话也放上面，放在每个机器人下」）: 旧独立会话块撤除", () => {
    const src = readFileSync("src/xlb/XlbShell.tsx", "utf-8");
    // 2026-12-11 迁移（语义换防）: bot 容器撤 flex:1（bot 行少时不再占满侧栏留大片空白）→ 改为整侧栏 overflowY auto
    expect(src).toContain('overflowY: "auto", padding: "8px 8px 0"'); // bot 区可滚（无 flex:1）
    expect(src).not.toContain('overflowY: "auto", flex: 1, padding: "0 8px 8px"'); // 旧「独立会话滚动块」已撤
    expect(src).toContain("data-xlb-session-row"); // 会话行皮与锚点保留（XlbSessionRow 组件仍在）
  });
});
