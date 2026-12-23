"""回归: 数据 grounding 门漏收 web_search 实抓条目 (决策点 C)。

根因: react_core.py _extract_fetched_item_names 源过滤
`if tc.get("name") != "fetch_url": continue` 把 web_search 结果整类排除 —
merge_search_results 产出的编号行标题 (与 fetch_url 投影同形) 提不出来,
搜索型任务实抓 N 条标题, 交付物零引用仍放行 → 假完成。
修复位置: core/multi_agent_v2/agents/react_core.py —
源过滤改收 ("fetch_url", "web_search")。

守卫目标 (SimpleNamespace ctx 鸭子类型, 纯函数, hermetic):
  1) 产出型任务 + web_search 实抓 2 条 + 交付物零引用 → blocked
     (修复前 web_search 被跳过 → names 空 → 门 no-op → 红)
  2) 交付物引用了任一提取标题 → 放行
  3) fetch_url-only fixture 仍能提取 (不回归旧通道)
注: 标题后处理 .split(" | ")[0].split("(")[0] 会截短标题 — 与 fetch_url
通道同等宽容度 (parity), fixture 标题不含这些分隔符。
"""
from types import SimpleNamespace

from core.multi_agent_v2.agents import react_core as rc

_TASK = "生成一份关于向量数据库的报告"

# 与 html_parser.merge_search_results 输出同形: header + 【引擎】 + 编号行 +
# 摘要行(缩进) + URL 行(缩进)。header/引擎行/摘要行/URL 行均不得命中编号行正则。
_WS_TEXT = (
    "搜索结果（共 2 条，来自 1 个引擎）\n"
    "\n【Bing】\n"
    "  1. Transformer 架构十年综述\n"
    "     一段摘要文本\n"
    "     https://example.com/a\n"
    "  2. Attention 机制新进展\n"
    "     另一段摘要文本\n"
    "     https://example.com/b"
)

_TITLE_1 = "Transformer 架构十年综述"
_TITLE_2 = "Attention 机制新进展"


def _web_search_entry():
    """真实形状: 成功的 tool_results 行 + handler 新格式, 经 _fmt_res 展平。"""
    return {
        "tool_call": {"name": "web_search", "arguments": {"query": "向量数据库 综述"}},
        "success": True,
        "result": {"ok": True, "data": _WS_TEXT},
    }


def _fetch(names):
    lines = [f"[JSON 投影] 字段 'items' 共 {len(names)} 条，展示前 {len(names)} 条"]
    for i, n in enumerate(names, 1):
        lines.append(f"{i}. full_name={n} | stargazers_count={i * 10}")
    return {
        "tool_call": {"name": "fetch_url",
                      "arguments": {"url": "https://api.github.com/search/repositories?q=x"}},
        "success": True,
        "result": {"ok": True, "data": "\n".join(lines)},
    }


def _ctx(final_answer, tools):
    return SimpleNamespace(
        task_description=_TASK, tool_results=list(tools),
        final_answer=final_answer, exit_reason="",
        _is_subagent=False, forced_instructions="",
    )


def test_web_search_titles_extracted_and_gate_blocks():
    """web_search 实抓标题必须进提取 → 零引用交付物被拒收。"""
    ctx = _ctx("报告已生成, 总体结论: 检索增强是趋势。", [_web_search_entry()])
    names = rc._extract_fetched_item_names(ctx)
    assert names, (
        "web_search 结果必须能提取出条目名 — 源过滤漏收 web_search (决策点 C)"
    )
    assert _TITLE_1 in names and _TITLE_2 in names, f"标题提取不完整: {names}"

    blocked, instr = rc._data_reference_gate(ctx)
    assert blocked, "产出型任务 + 实抓 2 条标题 + 交付物零引用 → 必须拒收"
    assert ctx.exit_reason == "data_reference_missing"
    assert _TITLE_1 in instr, "纠正指令要列出缺失的实抓条目"


def test_web_search_gate_passes_when_deliverable_cites_title():
    ctx = _ctx(f"首推 {_TITLE_1}, 其次 {_TITLE_2}。", [_web_search_entry()])
    blocked, _ = rc._data_reference_gate(ctx)
    assert not blocked, "交付物引用了实抓标题 → 必须放行"


def test_fetch_url_still_extracts_names():
    """旧通道 (fetch_url JSON 投影) 不回归。"""
    ctx = _ctx("报告已写好。", [_fetch(["owner0/repo0", "owner1/repo1"])])
    names = rc._extract_fetched_item_names(ctx)
    assert names == ["owner0/repo0", "owner1/repo1"], f"fetch_url 提取回归: {names}"
