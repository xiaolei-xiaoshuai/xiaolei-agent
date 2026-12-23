"""@ 定向解析（纯函数，无 IO / 无 LLM）。

边界规则（移植 OpenMausBot shared/mention-boundary.ts，渲染/路由共用）：
  1. @ 前面必须是 行首 / 空白 / 开括号引号类 → `https://x/@ada`（URL）不算定向，
     `(@ada)` `**@ada**` 算（开括号/Markdown 标记放行）。
  2. 名字后面不能跟 字母/数字/Unicode 标记 → `@ada` 不误中成员 `@adams`。

成员身份用 (id, name) 表达；@ 匹配按 name 或 id 均可命中（id 优先长名排序，
防前缀碰撞）。ALL_TOKENS 是扇出哨兵（@all / @所有人），由 routing 展开成全员。
"""
from __future__ import annotations

import re
import unicodedata
from typing import Dict, List, Sequence

# 开括号/引号类前缀（对齐 OpenMausBot OPENING_MENTION_BOUNDARY）
_OPENING_MENTION_BOUNDARY = re.compile(
    "[(*_~\\[{<'\"‘“〈《「『【（]"
)

# @all 扇出哨兵（OpenMausBot __everyone__ 口径 + 中文）
ALL_TOKENS: frozenset = frozenset({"all", "everyone", "所有人", "全体"})


def is_mention_boundary(text: str, at: int) -> bool:
    """at 位置的 @ 是否算独立 mention 的开头。"""
    if at == 0:
        return True
    prev = text[at - 1]
    if prev.isspace():
        return True
    return bool(_OPENING_MENTION_BOUNDARY.match(prev))


def _is_word_char(ch: str) -> bool:
    """对齐 JS \\p{L}\\p{N}\\p{M}_ 的零依赖实现（CJK/全角数字也算词字符）。"""
    if ch == "_":
        return True
    return unicodedata.category(ch)[0] in ("L", "N", "M")


def is_mention_name_continuation(value: str) -> bool:
    """value（@ 后、候选名之后的剩余串）以词字符开头 → 是更长名字的延续，不命中。"""
    return value[:1] != "" and _is_word_char(value[0])


def _candidates(members: Sequence[Dict[str, str]]) -> List[Dict[str, str]]:
    """长名优先（@adams 先于 @ada 试匹配，防前缀误中）+ 过滤空名。"""
    out = []
    for m in members:
        name = (m.get("name") or "").strip()
        sid = (m.get("id") or "").strip()
        if not name and not sid:
            continue
        out.append({"id": sid, "name": name or sid})
    return sorted(out, key=lambda m: -len(m["name"]))


def mentioned_targets(
    text: str, members: Sequence[Dict[str, str]], all_token_sentinel: str = "ALL"
) -> List[str]:
    """扫出 text 里 @ 到的成员，按出现顺序返回成员 id 列表。

    命中规则：@ 后紧跟成员 name 或 id 且 (a) @ 在边界 (b) 名字后面不跟词字符。
    @all/@所有人 → 返回 [all_token_sentinel]（routing 负责展开成全员）。
    未命中任何成员 → []。重复 @ 同一成员只记一次（保序去重）。
    """
    cands = _candidates(members)
    found: List[str] = []
    seen = set()
    i = 0
    while True:
        at = text.find("@", i)
        if at == -1:
            break
        i = at + 1
        if not is_mention_boundary(text, at):
            continue
        rest = text[at + 1:]
        for c in cands:
            if rest.lower().startswith(c["name"].lower()):
                tail = rest[len(c["name"]):]
                if is_mention_name_continuation(tail):
                    continue
                if c["id"] not in seen:
                    seen.add(c["id"])
                    found.append(c["id"])
                break
        else:
            head = rest.split("@", 1)[0] if "@" in rest else rest.split()[0] if rest.split() else ""
            if head.lower() in ALL_TOKENS:
                if all_token_sentinel not in seen:
                    seen.add(all_token_sentinel)
                    found.append(all_token_sentinel)
    return found


__all__ = [
    "ALL_TOKENS",
    "is_mention_boundary",
    "is_mention_name_continuation",
    "mentioned_targets",
]
