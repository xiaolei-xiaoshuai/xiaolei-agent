"""工具货架目录 — 按 server 分组的一行短清单 + 按需展开（2026-11-14）

对齐 OpenCode `packages/core/src/codemode/catalog.ts` 的披露语义：

- 内置工具（`__builtin__`）= 承重货架，**永远全量进 LLM 工具表**（pinned，
  不进预算竞争）；
- 非内置工具（MCP / 插件 MCP）= 货架：常驻目录一行（`<server> 共 N 件，展示 M 件`
  + 每行 `- name // <描述首行截 120>`），按 `INLINE_BUDGET` 字符预算**各货架公平轮转**
  展示签名行；没展示全的货架保留 "N shown" 提示牌，不静默丢弃；
- 工具名撞伪工具名 `tool_search` 时（真实工具名是 `_safe()` 清洗过的），货架行
  原样保留，展开走真工具。

红线：
- 纯函数 + 无 IO（渲染路径只读内存，对齐 AGENTS.md 红线）；
- `shelf_on()` 默认 False —— 开启（env `XIAOLEI_TOOL_SHELF=1`）前全量平铺行为不变；
- 承重工具 pinned 名单取自 `ALWAYS_KEEP_TOOLS`（单一来源），别另开一份。

回滚：`XIAOLEI_TOOL_SHELF=0` → 全量平铺老行为。
"""

import json
import logging
import os
from typing import Dict, List, Sequence

logger = logging.getLogger(__name__)

SERVER_BUILTIN = "__builtin__"
SERVER_MCP_AWESOME = "__mcp__"
SHELF_PSEUDO_TOOL = "tool_search"

# 货架目录的字符预算（4 字符 ≈ 1 token，对齐 OpenCode `INLINE_BUDGET=2_000` 字符
# 量级；我们 MCP 工具更多，上调到 4_000 ≈ 1k token）。
SHELF_INLINE_BUDGET_CHARS = int(os.environ.get("XIAOLEI_TOOL_SHELF_BUDGET", "4000"))
SHELF_LINE_DESC_LIMIT = 120  # 描述首行截断（同 OpenCode DESCRIPTION_LIMIT）
_CHARS_PER_TOKEN = 4

def shelf_on() -> bool:
    """货架披露开关（默认 off = 全量平铺老行为；`XIAOLEI_TOOL_SHELF=1` 开）。"""
    return os.environ.get("XIAOLEI_TOOL_SHELF", "0") == "1"


def _first_line_desc(description: str) -> str:
    line = (description or "").split("\n", 1)[0].strip()
    if len(line) > SHELF_LINE_DESC_LIMIT:
        line = line[: SHELF_LINE_DESC_LIMIT - 3] + "..."
    return line


def _listing_line(name: str, description: str) -> str:
    """单个工具签名行：`  - name // <描述首行截断>`（对齐 OpenCode listing()）。"""
    d = _first_line_desc(description)
    return f"  - {name}{' // ' + d if d else ''}"


def _shelf_block(server: str, tools: Sequence, budget_chars: int) -> str:
    """单货架：固定行（货架名 + 共 N 件/展示 M 件）+ 按原序填入预算的签名行。

    预算不足时只放得下的进目录，没展示全的保留 "M more" 提示牌（不静默丢弃，
    对齐 OpenCode "N tools, M shown"）。固定行自身也占预算。
    """
    header = f"- {server} ({len(tools)} tools"
    rows: List[str] = []
    cost = 0
    for t in tools:
        line = _listing_line(
            getattr(t, "name", "") or "",
            getattr(t, "description", ""),
        )
        # 第一行先算固定行开销（header 未闭合），之后按 len(line)+1：
        if not rows:
            est = cost + len(line) + len(header) + 8
        else:
            est = cost + len(line) + 1
        if est > budget_chars:
            break
        rows.append(line)
        cost = est
    total = len(tools)
    shown = len(rows)
    block_lines = [header + f", {shown} shown)" if shown < total else header + ")"]
    block_lines.extend(rows)
    if shown < total:
        block_lines.append(
            f"  … {total - shown} more, use tool_search(query=\"{server}\") for full list"
        )
    return "\n".join(block_lines)


def build_shelf_listing(
    tools: Sequence,
    budget_chars: int = SHELF_INLINE_BUDGET_CHARS,
) -> str:
    """全工具表 → 货架目录文本（按 server 分组，内置货架在前，非内置按名排）。

    返回给 LLM 的「目录」—— 非内置工具完整 schema 藏起，只留货架行 + 展示行。
    纯函数：输入 ToolDefinition-like 对象序列（.name/.description/.server/.tags），无 IO。
    """
    by_server: Dict[str, List] = {}
    for t in tools:
        srv = getattr(t, "server", "") or ""
        if "stub" in (getattr(t, "tags", None) or []):
            continue
        # 承重内置工具不进货架 —— 调用方全量进 LLM 工具表 (pinned 语义)。
        if srv == SERVER_BUILTIN:
            continue
        by_server.setdefault(srv, []).append(t)

    out: List[str] = []
    for srv in sorted(by_server.keys()):
        out.append(_shelf_block(srv, by_server[srv], budget_chars))
    return "\n".join(out)


def build_tool_search_def() -> Dict:
    """`tool_search` 伪工具定义 —— 按需展开货架里没展示全的工具完整 schema。

    参数：query（工具名/子串/货架名，空 = 列全部非内置工具名）。
    返回由调用方（react_core 拦截路径）查注册表填充；这里只给定义。
    """
    return {
        "type": "function",
        "function": {
            "name": SHELF_PSEUDO_TOOL,
            "description": (
                "Search the tool shelf for tool definitions not shown in the shelf listing. "
                "Pass a tool name, substring, or server (shelf) name to get its full JSON schema. "
                "Omit query to list all shelf tool names by server. "
                "Builtin tools are always available directly; only shelf (MCP/plugin) tools need this."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Tool name, name substring, or server name. Empty = list all shelf tool names.",
                    }
                },
                "required": ["query"],
            },
        },
    }


def render_tool_search_result(
    query: str,
    tools: Sequence,
    budget_chars: int = SHELF_INLINE_BUDGET_CHARS,
    max_full_schemas: int = 5,
) -> Dict:
    """伪工具结果（纯数据，由调用方包成 tool message）：

    - query 空 → 全量货架目录（build_shelf_listing）；
    - 命中工具名（精确/子串/server）→ 最多 max_full_schemas 个完整 schema；
    - 无命中 → 提示 + 货架目录。
    """
    q = (query or "").strip()
    non_builtin = [t for t in tools
                   if "stub" not in (getattr(t, "tags", None) or [])
                   and (getattr(t, "server", "") or "") not in (SERVER_BUILTIN,)]

    def _full(t) -> Dict:
        return {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters,
            "server": getattr(t, "server", ""),
        }

    if not q:
        return {
            "kind": "listing",
            "text": build_shelf_listing(non_builtin, budget_chars),
        }

    ql = q.lower()
    matched: List = []
    for t in non_builtin:
        nm = (getattr(t, "name", "") or "").lower()
        srv = (getattr(t, "server", "") or "").lower()
        if nm == ql or ql in nm or ql in srv:
            matched.append(t)

    if not matched:
        return {
            "kind": "listing",
            "note": f"No shelf tool matches '{q}'. Full shelf listing below.",
            "text": build_shelf_listing(non_builtin, budget_chars),
        }

    matched = matched[:max_full_schemas]
    return {
        "kind": "schemas",
        "matched": len(matched),
        "text": json.dumps(
            [_full(t) for t in matched],
            ensure_ascii=False,
            default=str,
        ),
    }


def collision_note() -> str:
    """货架目录末尾的碰撞说明（tool_search 被清洗成 _safe 名时给 LLM 指路）。"""
    return (
        f"Note: a shelf tool may be named '{SHELF_PSEUDO_TOOL}' (cleaned from a raw tool name). "
        f"If you meant that real tool, pass tool_search(query=\"{SHELF_PSEUDO_TOOL}\") to fetch its schema, "
        f"then call it by that name."
    )


__all__ = [
    "SHELF_PSEUDO_TOOL",
    "SHELF_INLINE_BUDGET_CHARS",
    "shelf_on",
    "build_shelf_listing",
    "build_tool_search_def",
    "render_tool_search_result",
    "collision_note",
]
