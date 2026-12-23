import { describe, expect, it } from "vitest";
import {
  ALL_TOKENS,
  atCompletionOptions,
  isMentionBoundary,
  isMentionNameContinuation,
  mentionSpans,
  mentionedTargets,
  type GroupMemberRef,
} from "./group-mentions";

/**
 * group-mentions 守卫（BOT 大圈 P0 T2）：规则集与 Python 侧
 * `tests/regress/test_regress_group_mentions_routing.py::TestMentionBoundary` 同源同矩阵
 * （OpenMausBot mention-boundary 语义）—— 任何一边改了边界规则，两边必须同改。
 */
const MEMBERS: GroupMemberRef[] = [
  { id: "s-ada", name: "ada" },
  { id: "s-adams", name: "adams" },
  { id: "s-xg", name: "xiaogou" },
];

describe("isMentionBoundary（与 Python 同矩阵）", () => {
  it("行首 / 空白后是边界", () => {
    expect(isMentionBoundary("@ada", 0)).toBe(true);
    expect(isMentionBoundary(" @ada", 1)).toBe(true);
    expect(isMentionBoundary("换行\n@ada", 3)).toBe(true);
  });

  it("开括号 / Markdown 标记后是边界", () => {
    expect(isMentionBoundary("(@ada)", 1)).toBe(true);
    expect(isMentionBoundary("**@ada** 干活", 2)).toBe(true);
    expect(isMentionBoundary("「@ada」", 1)).toBe(true);
    expect(isMentionBoundary("【@ada】", 1)).toBe(true);
    expect(isMentionBoundary("（@ada", 1)).toBe(true);
  });

  it("URL / 词中间 @ 不是边界", () => {
    expect(isMentionBoundary("https://x.com/@ada", 14)).toBe(false); // /@ 前是 /
    expect(isMentionBoundary("见@ada", 1)).toBe(false); // 词字符后不算
  });
});

describe("isMentionNameContinuation（词字符 = L/N/M/_，CJK 也算）", () => {
  it("字母/数字/下划线/CJK 延续拒绝", () => {
    expect(isMentionNameContinuation("m")).toBe(true);
    expect(isMentionNameContinuation("4")).toBe(true);
    expect(isMentionNameContinuation("_x")).toBe(true);
    expect(isMentionNameContinuation("跑一下")).toBe(true); // CJK 是词字符
  });
  it("空白 / 标点 / 空串放行", () => {
    expect(isMentionNameContinuation(" 跑一下")).toBe(false);
    expect(isMentionNameContinuation("。")).toBe(false);
    expect(isMentionNameContinuation("")).toBe(false);
  });
});

describe("mentionedTargets（路由定向口径）", () => {
  it("URL 里 @ 不算定向", () => {
    expect(mentionedTargets("看下 https://x.com/@ada 这个", MEMBERS)).toEqual([]);
  });
  it("开括号 / Markdown @ 算定向", () => {
    expect(mentionedTargets("(@ada) 跑一下", MEMBERS)).toEqual(["s-ada"]);
    expect(mentionedTargets("**@ada** 干活", MEMBERS)).toEqual(["s-ada"]);
  });
  it("长名优先：@ada 不误中 adams, @adams 命中 adams", () => {
    expect(mentionedTargets("@ada 跑", MEMBERS)).toEqual(["s-ada"]);
    expect(mentionedTargets("@adams 跑", MEMBERS)).toEqual(["s-adams"]);
  });
  it("名字延续拒绝：@adams 不命中 ada", () => {
    expect(mentionedTargets("@adams 跑", [{ id: "s-ada", name: "ada" }])).toEqual([]);
  });
  it("CJK 成员名", () => {
    expect(mentionedTargets("@小黑 查一下", [{ id: "s-z", name: "小黑" }])).toEqual(["s-z"]);
  });
  it("id 命中 = name 为空的成员拿 sid 兜底当名字（与路由侧同源，非任意 @id）", () => {
    expect(mentionedTargets("@s-z 跑", [{ id: "s-z", name: "" }])).toEqual(["s-z"]);
    // name 非空时 @ 成员 id 不命中（Python 同语义）
    expect(mentionedTargets("@s-ada 跑", MEMBERS)).toEqual([]);
  });
  it("大小写不敏感", () => {
    expect(mentionedTargets("@ADA 跑", MEMBERS)).toEqual(["s-ada"]);
  });
  it("@all / @所有人 → ALL 哨兵", () => {
    for (const tok of ["all", "所有人"]) {
      expect(mentionedTargets(`@${tok} 各自报告`, MEMBERS)).toContain("ALL");
    }
  });
  it("ALL_TOKENS 四词齐全（与 Python frozenset 对齐）", () => {
    expect([...ALL_TOKENS].sort()).toEqual(["all", "everyone", "全体", "所有人"]);
  });
  it("未命中任何成员 → []", () => {
    expect(mentionedTargets("随便聊聊", MEMBERS)).toEqual([]);
  });
  it("多 @ 保序 + 重复只记一次", () => {
    expect(mentionedTargets("@ada @xiaogou @ada", MEMBERS)).toEqual(["s-ada", "s-xg"]);
  });
});

describe("mentionSpans（渲染高亮口径，与 targets 同源）", () => {
  it("span 覆盖 @ 到名字末位", () => {
    const spans = mentionSpans("@ada 跑一下", MEMBERS);
    expect(spans).toEqual([{ start: 0, end: 4, target: "s-ada" }]);
    expect(spans[0] ? "@ada".slice(0, 4) : "").toBe("@ada");
  });
  it("URL @ 不高亮", () => {
    expect(mentionSpans("https://x.com/@ada", MEMBERS)).toEqual([]);
  });
  it("@所有人 高亮哨兵 span", () => {
    const spans = mentionSpans("@所有人 报告", MEMBERS);
    expect(spans).toEqual([{ start: 0, end: 4, target: "ALL" }]);
  });
  it("targets 与 spans 成员一一对应（同扫描）", () => {
    const text = "@xiaogou 和 @ada";
    expect(mentionSpans(text, MEMBERS).map((s) => s.target)).toEqual(mentionedTargets(text, MEMBERS));
  });
});

describe("atCompletionOptions（输入框 @ 补全）", () => {
  it("刚打 @ 列全部成员（长名优先）", () => {
    const r = atCompletionOptions("@", MEMBERS);
    expect(r?.options.map((m) => m.name)).toEqual(["xiaogou", "adams", "ada"]);
  });
  it("前缀过滤按 name（与路由同源；不做 id 前缀匹配）", () => {
    const r = atCompletionOptions("@ad", MEMBERS);
    expect(r?.options.map((m) => m.id)).toEqual(["s-adams", "s-ada"]);
    expect(atCompletionOptions("@s-x", MEMBERS)).toBeNull();
    expect(atCompletionOptions("@s-z", [{ id: "s-z", name: "" }])?.options.map((m) => m.id)).toEqual(["s-z"]);
  });
  it("URL 里的 @ 不弹补全", () => {
    expect(atCompletionOptions("https://x.com/@ad", MEMBERS)).toBeNull();
  });
  it("@ 后已打空格 → 补全关闭", () => {
    expect(atCompletionOptions("@ada 跑 再 @", MEMBERS)?.options.length ?? 0).toBe(3);
    expect(atCompletionOptions("@ada 跑 @ ", MEMBERS)).toBeNull();
  });
  it("无 @ → null", () => {
    expect(atCompletionOptions("打个招呼", MEMBERS)).toBeNull();
  });
  it("前缀无命中 → null（不硬列）", () => {
    expect(atCompletionOptions("@qqq", MEMBERS)).toBeNull();
  });
});
