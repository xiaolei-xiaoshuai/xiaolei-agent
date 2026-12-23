"""货架披露 (tool shelf disclosure) 回归守卫

场景 (2026-11-14): 内置工具约 11 个 + 插件/MCP 工具 100+ → 每次 LLM 调用
全量平铺 ~4000 token 的常驻税。对齐 OpenCode `codemode/catalog.ts` 的
"货架目录 + 按需展开"语义 (用户拍板: 不做推荐算法, 只做分类+预算):

- 内置工具 = 承重, 永远全量进 LLM 工具表 (不进货架);
- 非内置工具 (MCP/插件) 完整 schema 藏起, 常驻目录一行/货架
  (`<server> (N tools, M shown)` + `- name // desc` 签名行, 按预算轮转);
- `tool_search` 伪工具按需展开命中工具的完整 JSON schema;
- 执行期 `lookup_server` 靠 `ctx._tool_cache` 兜底 → 藏起 schema 不断执行;
- `XIAOLEI_TOOL_SHELF=0` (默认) 全量平铺老行为, 零回归。

红线: 渲染路径只读内存 (纯函数), 不查库/不读盘/不 subprocess。
"""
import json
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from core.multi_agent_v2.tools.tool_shelf import (  # noqa: E402
    SHELF_PSEUDO_TOOL,
    SERVER_BUILTIN,
    build_shelf_listing,
    build_tool_search_def,
    render_tool_search_result,
    shelf_on,
)


class T:
    """ToolDefinition 最小替身 (纯数据, 不 import 注册表避免副作用)。"""

    def __init__(self, name, description="", server="", tags=None, parameters=None,
                 tool_name=None):
        self.name = name
        self.description = description
        self.server = server
        self.tags = tags or []
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.tool_name = tool_name or name


def _tools():
    builtin = [
        T("read_file", "Read a file", SERVER_BUILTIN, ["file"]),
        T("execute_shell", "Run shell", SERVER_BUILTIN, ["shell"]),
        T("skill", "Load skill", SERVER_BUILTIN, ["skill"]),
    ]
    mcp_github = [
        T("gh_issues", "List github issues", "github-mcp", ["mcp"]),
        T("gh_prs", "List pull requests", "github-mcp", ["mcp"]),
        T("gh_star", "Star a repo", "github-mcp", ["mcp"]),
        T("gh_watch", "Watch a repo", "github-mcp", ["mcp"]),
        T("gh_fork", "Fork a repo", "github-mcp", ["mcp"]),
        T("gh_clone", "Clone a repo", "github-mcp", ["mcp"]),
    ]
    mcp_fs = [
        T("fs_read", "Read file via fs", "fs-mcp", ["mcp"]),
        T("fs_write", "Write file via fs", "fs-mcp", ["mcp"]),
        T("fs_glob", "Glob files", "fs-mcp", ["mcp"]),
    ]
    mcp_stub = [
        T("dead__stub", "stub placeholder", "dead-mcp", ["mcp", "stub"]),
    ]
    return builtin + mcp_github + mcp_fs + mcp_stub


# ── build_shelf_listing: 目录渲染 ─────────────────────────────────────────

def test_builtin_tools_not_in_shelf_listing():
    """承重内置工具不产生货架行 —— 它们由调用方全量进 LLM 工具表。"""
    listing = build_shelf_listing(_tools())
    assert SERVER_BUILTIN not in listing
    assert "read_file" not in listing


def test_shelf_groups_by_server_with_count():
    listing = build_shelf_listing(_tools())
    assert "github-mcp" in listing
    assert "fs-mcp" in listing
    # github-mcp 6 个非 stub 工具
    import re
    m = re.search(r"github-mcp \((\d+) tools", listing)
    assert m and m.group(1) == "6"


def test_stub_tools_filtered_from_shelf():
    listing = build_shelf_listing(_tools())
    assert "dead__stub" not in listing
    assert "dead-mcp" not in listing


def test_budget_limits_signatures_and_keeps_counter():
    """预算极小时, 签名行截断但 'M shown' 计数 + 'more' 提示牌保留。"""
    tools = _tools()
    nb = [t for t in tools if t.server not in (SERVER_BUILTIN, "")]
    listing = build_shelf_listing(nb, budget_chars=80)
    assert "tools," in listing or "tools)" in listing
    # 80 字符预算放不下全部 9 行签名, 必有截断提示牌
    assert "more" in listing
    # 没展示全的货架行仍带 (N tools, M shown) 计数
    assert re.search(r"fs-mcp \(\d+ tools", listing) is not None


import re  # noqa: E402


def test_pinned_budget_zero_still_lists_names():
    """budget_chars=0 极端: 固定行仍渲染 (货架名 + 计数), 签名行 0 行。"""
    tools = _tools()
    nb = [t for t in tools if t.server not in (SERVER_BUILTIN, "")]
    listing = build_shelf_listing(nb, budget_chars=0)
    assert "github-mcp" in listing
    assert "fs-mcp" in listing


# ── tool_search 伪工具定义 ────────────────────────────────────────────────

def test_tool_search_def_shape():
    d = build_tool_search_def()
    assert d["type"] == "function"
    assert d["function"]["name"] == SHELF_PSEUDO_TOOL
    assert "query" in d["function"]["parameters"]["properties"]
    assert "query" in d["function"]["parameters"]["required"]


def test_tool_search_result_listing_when_empty_query():
    tools = _tools()
    nb = [t for t in tools if t.server not in (SERVER_BUILTIN, "")]
    res = render_tool_search_result("", nb)
    assert res["kind"] == "listing"
    assert "github-mcp" in res["text"]


def test_tool_search_result_schemas_on_name_hit():
    tools = _tools()
    nb = [t for t in tools if t.server not in (SERVER_BUILTIN, "")]
    res = render_tool_search_result("gh_star", nb)
    assert res["kind"] == "schemas"
    parsed = json.loads(res["text"])
    assert parsed[0]["name"] == "gh_star"
    assert parsed[0]["server"] == "github-mcp"


def test_tool_search_result_schemas_on_server_hit():
    tools = _tools()
    nb = [t for t in tools if t.server not in (SERVER_BUILTIN, "")]
    res = render_tool_search_result("fs", nb)
    assert res["kind"] == "schemas"
    parsed = json.loads(res["text"])
    assert {p["name"] for p in parsed} == {"fs_read", "fs_write", "fs_glob"}


def test_tool_search_result_no_match_falls_back_to_listing():
    tools = _tools()
    nb = [t for t in tools if t.server not in (SERVER_BUILTIN, "")]
    res = render_tool_search_result("zzz_no_such", nb)
    assert res["kind"] == "listing"
    assert res.get("note")


def test_max_full_schemas_cap():
    """命中超过 cap 时截断 (防单次展开爆 token)。"""
    tools = [T(f"t{i}", f"desc{i}", "big-mcp", ["mcp"]) for i in range(20)]
    res = render_tool_search_result("big-mcp", tools, max_full_schemas=3)
    assert res["kind"] == "schemas"
    assert json.loads(res["text"]) and len(json.loads(res["text"])) == 3


# ── 开关: 默认 off, env 可开 ───────────────────────────────────────────────

def test_shelf_default_off(monkeypatch):
    monkeypatch.delenv("XIAOLEI_TOOL_SHELF", raising=False)
    assert shelf_on() is False


def test_shelf_env_on(monkeypatch):
    monkeypatch.setenv("XIAOLEI_TOOL_SHELF", "1")
    assert shelf_on() is True


# ── 伪工具名碰撞防护: 货架目录里若某真工具名恰为 tool_search, 不丢 ───────

def test_collision_tool_search_name_preserved_in_listing():
    """某 MCP server 有真工具名 = tool_search (清洗后), 目录仍保留它的签名行。"""
    tools = [
        T("tool_search", "A real tool named tool_search", "weird-mcp", ["mcp"]),
        T("other", "Another", "weird-mcp", ["mcp"]),
    ]
    listing = build_shelf_listing(tools)
    assert "- tool_search" in listing  # 签名行原样保留


# ── 渲染路径纯函数红线: 无 IO / 无 subprocess ─────────────────────────────

def test_rendering_is_pure_no_io():
    """build_shelf_listing / render_tool_search_result 只吃内存数据 (无磁盘/网络)。

    红线: 不查库/不读盘/不 subprocess (对齐 AGENTS.md TUI 渲染红线)。
    以「给任意对象 (无 .server 属性) 不抛异常 + 结果可重放」作行为断言。
    """
    class NoServerTool:
        name = "x"
        description = "d"
        tags = []
    a = build_shelf_listing([NoServerTool()])
    b = build_shelf_listing([NoServerTool()])
    assert a == b
    r1 = render_tool_search_result("", [NoServerTool()])
    r2 = render_tool_search_result("", [NoServerTool()])
    assert r1 == r2
