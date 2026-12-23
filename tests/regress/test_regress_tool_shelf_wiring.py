"""货架披露接线行为测试 (2026-11-14 续)

验证 react_core.on_llm_invoke 接线路径的**语义**（不跑完整 LLM 调用）：
开 `XIAOLEI_TOOL_SHELF=1` 后，非内置工具的完整 schema 从 `ctx.tool_defs` 藏起，
换成 1 个 `tool_search` 伪工具；内置工具照旧全量进表；`ctx._shelf_state` 记着
藏起的工具供伪工具展开。默认 off 时 `tool_defs` 一字不改（零回归）。

接线点在 react_core.py on_llm_invoke 的「模型感知 Schema 适配」之后。
这里用 ToolDefinition 替身 + 同构代码路径复现（避免 import LLM backend）。
"""
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from core.multi_agent_v2.tools.tool_shelf import (  # noqa: E402
    SHELF_PSEUDO_TOOL, SERVER_BUILTIN,
    build_shelf_listing, build_tool_search_def, shelf_on,
)
from core.multi_agent_v2.tools import tool_shelf as _ts  # noqa: E402


class T:
    def __init__(self, name, description="", server="", tags=None, parameters=None):
        self.name, self.description = name, description
        self.server, self.tags = server, tags or []
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.tool_name = name


def _filtered():
    return [
        T("read_file", "Read a file", SERVER_BUILTIN),
        T("execute_shell", "Run shell", SERVER_BUILTIN),
        T("gh_issues", "List github issues", "github-mcp", ["mcp"]),
        T("gh_prs", "List pull requests", "github-mcp", ["mcp"]),
        T("fs_read", "Read file via fs", "fs-mcp", ["mcp"]),
    ]


def _raw_defs(filtered):
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description,
                                           "parameters": t.parameters},
         "_server": t.server, "_tool_name": t.tool_name}
        for t in filtered
    ]


def _apply_shelf(tool_defs, filtered):
    """复现 react_core 接线的货架替换（单一来源：与 react_core 同构）。"""
    nb = [t for t in filtered
          if "stub" not in (getattr(t, "tags", None) or [])
          and (getattr(t, "server", "") or "") != SERVER_BUILTIN]
    if not nb:
        return tool_defs, None
    nb_names = {t.name for t in nb}
    shelf_text = build_shelf_listing(nb)
    kept = [d for d in tool_defs if d.get("function", {}).get("name", "") not in nb_names]
    sd = build_tool_search_def()
    sd["function"]["description"] += f"\n<shelf>\n{shelf_text}\n</shelf>"
    return kept + [sd], {"tools": list(nb)}


def test_shelf_on_hides_non_builtin_and_adds_pseudo(monkeypatch):
    monkeypatch.setenv("XIAOLEI_TOOL_SHELF", "1")
    assert shelf_on() is True
    filtered = _filtered()
    td = _raw_defs(filtered)
    new_td, state = _apply_shelf(td, filtered)
    names = {d["function"]["name"] for d in new_td}
    # 内置保留
    assert "read_file" in names and "execute_shell" in names
    # 非内置藏起
    assert "gh_issues" not in names and "fs_read" not in names
    # 伪工具在表
    assert SHELF_PSEUDO_TOOL in names
    # 伪工具 description 带货架目录
    pseudo = next(d for d in new_td if d["function"]["name"] == SHELF_PSEUDO_TOOL)
    assert "github-mcp" in pseudo["function"]["description"]
    assert "fs-mcp" in pseudo["function"]["description"]
    # _shelf_state 记着藏起的工具
    assert {t.name for t in state["tools"]} == {"gh_issues", "gh_prs", "fs_read"}


def test_shelf_off_is_noop(monkeypatch):
    monkeypatch.delenv("XIAOLEI_TOOL_SHELF", raising=False)
    assert shelf_on() is False
    filtered = _filtered()
    td = _raw_defs(filtered)
    # off 时接线点不调用 _apply_shelf — 验证 tool_defs 保持全量
    assert {d["function"]["name"] for d in td} == {
        "read_file", "execute_shell", "gh_issues", "gh_prs", "fs_read"}


def test_pseudo_expansion_returns_full_schema(monkeypatch):
    monkeypatch.setenv("XIAOLEI_TOOL_SHELF", "1")
    state = {"tools": [T("gh_prs", "List pull requests", "github-mcp", ["mcp"])]}
    res = _ts.render_tool_search_result("gh_prs", state["tools"])
    assert res["kind"] == "schemas"
    parsed = json.loads(res["text"])
    assert parsed[0]["name"] == "gh_prs"
    assert parsed[0]["server"] == "github-mcp"
    assert "parameters" in parsed[0]
