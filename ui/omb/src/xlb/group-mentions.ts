/**
 * group-mentions — BOT 大圈（群）@ 定向解析的 TS 侧纯函数（P0 T2）。
 *
 * 硬规则：渲染高亮 / 路由定向必须共用同一份规则 —— 本文件是 `core/group/mentions.py`
 * 的 1:1 移植（边界规则源头：OpenMausBot shared/mention-boundary.ts）：
 *   1. @ 前面必须是 行首 / 空白 / 开括号引号类 → URL 里的 `/@ada` 不算定向，
 *      `(@ada)` `**@ada**` 算（开括号 / Markdown 标记放行）；
 *   2. 名字后面不能跟 字母/数字/Unicode 标记 → `@ada` 不误中成员 `@adams`。
 * 守卫口径与 Python 侧 `tests/regress/test_regress_group_mentions_routing.py` 对齐
 * （同一组样例矩阵，两边分别锁死，防漂移）：
 *   tests/regress/test_regress_group_mentions_routing.py ↔ 本文件的 .test.ts。
 */

export interface GroupMemberRef {
  id: string;
  name: string;
}

/** @all 扇出哨兵（对齐 Python ALL_TOKENS：OpenMausBot __everyone__ 口径 + 中文） */
export const ALL_TOKENS: readonly string[] = ["all", "everyone", "所有人", "全体"];

/** 哨兵 id：mentionedTargets/mentionSpans 命中全员扇出时返回 "ALL" */
export const ALL_SENTINEL = "ALL";

// 开括号/引号类前缀（1:1 Python _OPENING_MENTION_BOUNDARY：( * _ ~ \ [ { < ' " + 全角/中文开引号）
const OPENING_MENTION_BOUNDARY = /[(*_~\\[{<'"‘“〈《「『【（]/;
// 词字符（对齐 Python 零依赖版 \p{L}\p{N}\p{M}_：CJK / 全角数字也算词字符）
const WORD_CHAR = /[\p{L}\p{N}\p{M}_]/u;

export function isMentionBoundary(text: string, at: number): boolean {
  /** at 位置的 @ 是否算独立 mention 的开头（行首/空白/开括号引号类）。 */
  if (at === 0) return true;
  const prev = text[at - 1];
  if (/\s/u.test(prev)) return true;
  return OPENING_MENTION_BOUNDARY.test(prev);
}

export function isMentionNameContinuation(value: string): boolean {
  /** value（@ 后、候选名之后的剩余串）以词字符开头 → 是更长名字的延续，不命中。 */
  return value.length > 0 && WORD_CHAR.test(value[0]);
}

export interface MentionSpan {
  start: number; // @ 的位置（含）
  end: number; // 名字末位（不含）
  target: string; // 成员 id 或 ALL_SENTINEL
}

interface ScanResult {
  targets: string[];
  spans: MentionSpan[];
}

/** 长名优先 + 过滤空名（对齐 Python _candidates：@adams 先于 @ada 试匹配，防前缀碰撞） */
function candidates(members: GroupMemberRef[]): GroupMemberRef[] {
  const out: GroupMemberRef[] = [];
  for (const m of members) {
    const name = (m.name || "").trim();
    const sid = (m.id || "").trim();
    if (!name && !sid) continue;
    out.push({ id: sid, name: name || sid });
  }
  return out.sort((a, b) => b.name.length - a.name.length);
}

/** 一次扫描同时产出 targets（出现序去重）与 spans（同 target 只保留首个 span） */
function scan(text: string, members: GroupMemberRef[]): ScanResult {
  const cands = candidates(members);
  const found: string[] = [];
  const spans: MentionSpan[] = [];
  const seen = new Set<string>();
  let i = 0;
  for (;;) {
    const at = text.indexOf("@", i);
    if (at === -1) break;
    i = at + 1;
    if (!isMentionBoundary(text, at)) continue;
    const rest = text.slice(at + 1);
    let hit: GroupMemberRef | null = null;
    for (const c of cands) {
      if (rest.toLowerCase().startsWith(c.name.toLowerCase())) {
        if (!isMentionNameContinuation(rest.slice(c.name.length))) {
          hit = c;
          break;
        }
      }
    }
    if (hit) {
      if (!seen.has(hit.id)) {
        seen.add(hit.id);
        found.push(hit.id);
        spans.push({ start: at, end: at + 1 + hit.name.length, target: hit.id });
      }
      continue;
    }
    // 无成员命中 → ALL_TOKENS 判定（对齐 Python for/else：只在无成员匹配时看）
    const head = rest.includes("@") ? rest.slice(0, rest.indexOf("@")) : (rest.trim().split(/\s+/)[0] ?? "");
    if (head && ALL_TOKENS.some((t) => head.toLowerCase() === t)) {
      if (!seen.has(ALL_SENTINEL)) {
        seen.add(ALL_SENTINEL);
        found.push(ALL_SENTINEL);
        spans.push({ start: at, end: at + 1 + head.length, target: ALL_SENTINEL });
      }
    }
  }
  return { targets: found, spans };
}

/** 扫出 text 里 @ 到的成员，按出现顺序返回成员 id 列表（重复只记一次）。
 *  @all/@所有人 → 含 ALL_SENTINEL；未命中 → []。 */
export function mentionedTargets(text: string, members: GroupMemberRef[], sentinel: string = ALL_SENTINEL): string[] {
  const r = scan(text, members);
  return sentinel === ALL_SENTINEL ? r.targets : r.targets.map((t) => (t === ALL_SENTINEL ? sentinel : t));
}

/** 渲染用：把 text 切好的 mention span 列表（供视图高亮 @ 片段；规则与路由同源）。 */
export function mentionSpans(text: string, members: GroupMemberRef[]): MentionSpan[] {
  return scan(text, members).spans;
}

/** @ 成员补全候选（输入框打字时）：取最近一个「边界合法、后面还没有空格」的 @ token，
 *  按 query（@ 与光标间内容）前缀过滤成员（name 或 id, 不区分大小写）。
 *  无合法 @ → null（不弹补全）。 */
export function atCompletionOptions(
  input: string,
  members: GroupMemberRef[],
): { query: string; atPos: number; options: GroupMemberRef[] } | null {
  const lastAt = input.lastIndexOf("@");
  if (lastAt === -1) return null;
  if (!isMentionBoundary(input, lastAt)) return null;
  const query = input.slice(lastAt + 1);
  if (query === "") {
    // 刚打完 @：列全部成员（长名优先，同路由口径）
    return { query: "", atPos: lastAt, options: candidates(members) };
  }
  if (/\s/u.test(query)) return null; // 空格后 @ token 已关闭，不再补全
  const q = query.toLowerCase();
  // 与路由侧同口径：候选名 = 显示名（name 为空才拿 id 兜底当名字），不做 id 前缀匹配
  // —— 否则下拉会给出路由不认的 @id（违反「高亮谁 = 派给谁」同源规则）
  const opts = candidates(members).filter((m) => m.name.toLowerCase().startsWith(q));
  return opts.length > 0 ? { query, atPos: lastAt, options: opts } : null;
}
