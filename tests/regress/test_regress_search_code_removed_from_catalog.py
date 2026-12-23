"""回归守卫: search_code 重复工具退役 — 单一搜索工具收敛到 search_files。

根因 (2026-12-20, 工具目录审查):
  search_code 同时以两种身份存在 — TOOL_ALIASES 里它是 search_files 的别名
  (tool_registry.py TOOL_ALIASES["search_code"]="search_files"), 同时又是
  _SANDBOX_TOOL_DEFS 里的真注册工具 (独立的 _handle_search_code)。别名解析
  (get_handler) 先查 _HANDLER_MAP, 真注册名直接命中 → 别名行永远不生效,
  LLM 的 <available_tools> 里出现两件互相重叠的搜索工具:
    - search_files: 带完整 prompt 描述 (prompts/tools/search_files.txt) +
      P0-3 同目标循环护栏 + 刀4 路径幻觉纠正 + _broad_search_refusal 宽起点拒绝;
    - search_code: 一行式描述, grep 实现是 search_files 的逐行重复拷贝,
      但**没有**循环护栏 / 路径纠正 / 广搜拒绝, 且参数面不同
      (多 context_lines/max_results, 少 literal_text/include/limit)。
  双实现已经漂移: 模型换一个工具名就换一套护栏语义。

修复 (2026-12-20):
  - 删除 search_code 的 ToolDefinition 与 _handle_search_code 重复实现;
  - TOOL_ALIASES["search_code"]→search_files 别名兜住旧名调用 (守卫/日志/计费
    按规范名);
  - prompts (explore.txt / sourcegraph_search.txt) 双工具叙事收敛为单一
    search_files;
  - tool_result.py 计费表 / text_utils.py 人话标题删除 search_code 条目。

守卫断言 (hermetic, 只读注册表 + tmp_path, 无外网 / 不碰生产目录):
  1. search_code 不再是注册工具 (ToolDefinition / 渲染目录 / handler map);
  2. 别名路由仍生效: get_handler("search_code") 返回 search_files 的 handler,
     旧名调用真跑通 (内容搜索命中);
  3. 别名调用的参数映射: 旧名惯性参数 query 传给 search_files 不炸
     (search_files 用 content_pattern; query 旧参数被忽略 → 引导层负责);
  4. explore prompt 不再把 search_code 列为独立工具;
  5. 重复实现不再回来: 模块级不再存在 _handle_search_code 符号
     (防"加回来时只加 handler 忘删别名"的半吊子回滚);
  6. search_files 本尊未受伤: content_pattern 搜索照常命中 + 循环护栏在。
"""

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools import tool_registry as tr
from core.multi_agent_v2.tools.tool_registry import (
    TOOL_ALIASES,
    _SANDBOX_TOOL_DEFS,
    get_tool_registry,
)

# 仅对 async 用例生效; 同步用例 (4/5) 不挂, 避免 pytest-asyncio 误标告警
_A = pytest.mark.asyncio


# ── 1: search_code 不再是注册工具 ────────────────────────────────────────────
@_A
async def test_search_code_not_a_registered_tool():
    names = {td.name for td in _SANDBOX_TOOL_DEFS}
    assert "search_code" not in names, (
        "search_code 已退役 — 不得再以注册工具身份进 <available_tools> "
        "(它是 search_files 的无护栏重复实现; 旧名由 TOOL_ALIASES 兜住)"
    )
    assert "search_files" in names, "规范名 search_files 必须仍在"
    assert "search_code" not in tr._HANDLER_MAP, "退役后不得有独立 handler"


@_A
async def test_rendered_catalog_has_no_search_code_entry():
    reg = get_tool_registry()
    if not reg._initialized:
        await reg.discover_all()
    text = await reg.render_system_prompt_tools()
    assert "\n  - search_code:" not in text, (
        "渲染出的工具目录不得再出现 search_code 条目 (模型会照目录调工具)"
    )
    # 规范名照常渲染, 且别名提示挂在 search_files 行上 (旧名仍可识别)
    assert "  - search_files:" in text
    assert "search_code" in text and "别名" in text, (
        "search_files 行应带 (别名: search_code) 提示, 让旧名调用仍被理解"
    )


# ── 2: 别名路由仍生效 ────────────────────────────────────────────────────────
@_A
async def test_alias_routes_to_search_files_handler():
    reg = get_tool_registry()
    if not reg._initialized:
        await reg.discover_all()
    assert TOOL_ALIASES.get("search_code") == "search_files"
    h_old = reg.get_handler("search_code")
    h_canon = reg.get_handler("search_files")
    assert h_old is not None and h_canon is not None
    assert h_old is h_canon, (
        "旧名 search_code 必须经 TOOL_ALIASES 路由到 search_files 的同一个 handler"
    )


@_A
async def test_old_name_call_actually_searches(tmp_path):
    """旧名调用 → 规范 handler 真跑通 (内容搜索命中)。"""
    d = tmp_path / "pkg"
    d.mkdir()
    (d / "mod.py").write_text("def alpha_func():\n    pass\n", encoding="utf-8")
    h = get_tool_registry().get_handler("search_files")
    res = await h({"content_pattern": "alpha_func", "path": str(d), "include": "*.py"})
    assert res["ok"], f"search_files 内容搜索应正常: {res}"
    assert "alpha_func" in str(res.get("data"))


# ── 3: 旧名惯性参数不炸 (query 被 search_files 忽略 → 明确报错引导) ──────────
@_A
async def test_old_name_query_param_gets_clear_error_not_silence(tmp_path):
    """旧名惯性传 query → search_files 明确要求 pattern/content_pattern, 不静默吞。

    旧 search_code 用 query; 模型惯性传 query 时, 规范 handler 必须报
    「需要 pattern 或 content_pattern 参数」—— 让模型自我纠正, 而不是
    返回一个看似成功的空结果。
    """
    h = get_tool_registry().get_handler("search_files")
    res = await h({"path": str(tmp_path), "query": "whatever"})
    assert res.get("ok") is False, "缺 pattern/content_pattern 必须明确报错"
    assert "content_pattern" in str(res.get("error") or res.get("data") or "")


# ── 4: explore prompt 不再列 search_code 为独立工具 ──────────────────────────
def test_explore_prompt_no_standalone_search_code():
    p = PROJECT_ROOT / "prompts" / "agents" / "explore.txt"
    body = p.read_text(encoding="utf-8")
    assert "search_code（关键词" not in body, (
        "explore prompt 不得再把 search_code 当独立工具列进工具面"
    )
    # 收敛叙事: 指引只指 search_files
    assert "search_files" in body


def test_sourcegraph_prompt_points_to_search_files_only():
    p = PROJECT_ROOT / "prompts" / "tools" / "sourcegraph_search.txt"
    body = p.read_text(encoding="utf-8")
    assert "search_files（glob）或 search_code" not in body, (
        "sourcegraph prompt 不得再给「search_files 或 search_code」双工具叙事"
    )


# ── 5: 重复实现不再回来 ──────────────────────────────────────────────────────
def test_no_duplicate_grep_handler_symbol():
    """模块级不再存在 _handle_search_code — 防半吊子回滚只加别名不删重复实现。"""
    assert not hasattr(tr, "_handle_search_code"), (
        "_handle_search_code 已删除 — search_files 的 _handle_grep_search 是唯一 grep 实现"
    )
    assert hasattr(tr, "_handle_grep_search"), "规范实现 _handle_grep_search 必须仍在"


# ── 6: search_files 本尊未受伤 (护栏在) ──────────────────────────────────────
@_A
async def test_search_files_loop_guard_still_alive(tmp_path):
    """P0-3 同目标循环护栏在 search_files 上仍生效 (第 3 次同目标被拦)。"""
    d = tmp_path / "repo"
    d.mkdir()
    (d / "a.py").write_text("x = 1\n", encoding="utf-8")
    h = get_tool_registry().get_handler("search_files")
    args = {"content_pattern": "zzz_nothing", "path": str(d),
            "include": "*.py", "_session_id": "searchcode-retired-guard"}
    # 清干净护栏状态, 防 crosstalk
    state = getattr(h, "_search_loop_state", None)
    if state is not None:
        state.clear()
    r1 = await h(dict(args))
    r2 = await h(dict(args))
    assert r1["ok"] and r2["ok"], f"前两次应正常执行: {r1} {r2}"
    r3 = await h(dict(args))
    # 第 3 次同目标同结果 (no_match) → 被拦 (err) 或带拦载提示
    combined = str(r3)
    assert (r3.get("ok") is False) or ("拦截" in combined) or ("同目标" in combined), (
        f"第 3 次同目标无匹配必须触发循环护栏: {r3}"
    )
    if state is not None:
        state.clear()
