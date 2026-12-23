"""回归: tool_evaluator "数据够了" 从字符数判定改为语义判定（条目计数）。

根因 (2026-09-21): fetch_url 原先按字符数判"数据状态: 充足"——2k 字符的截断残片
也会触发 "数据已就绪，直接输出答案，不要再调工具" 的假信号; 模型拿着残片就写报告。
修复 = 语义判定: 结果里已拿到 N 个具体条目才算充足; 非结构化长文本只报"已获取内容",
不下"别搜了"结论。

修复位置:
  - core/multi_agent_v2/agents/tool_evaluator.py: _count_fetched_items() + fetch_url 评估分支
守卫目标 (纯函数断言, hermetic):
  1) 投影头 "共 N 条" / "获取到 N 条热搜" → 语义计数, 小字符量也算充足
  2) N<5 → "不足" 且建议 per_page 补抓
  3) 3000 字符无结构残片 → 不再是 "数据已就绪...不要再调工具"
  4) 原始 JSON 数组也能计数
"""
import json

from core.multi_agent_v2.agents.tool_evaluator import (
    _count_fetched_items,
    evaluate_tool_result,
)


def _projection(total: int, per_item=3) -> str:
    return (
        f"[JSON 投影] 字段 'items' 共 {total} 条，展示前 {per_item} 条\n"
        + "\n".join(
            f"{i}. full_name=owner{i}/repo{i} | stargazers_count={i * 10}"
            for i in range(per_item)
        )
    )


def test_projection_header_counts_items_semantically():
    ev = evaluate_tool_result("fetch_url", _projection(total=12, per_item=12), True, {})
    assert "[数据状态: 充足]" in ev
    assert "12 个具体条目" in ev
    assert "不要继续搜索/补抓" in ev, "够数了才允许'别搜了'"


def test_few_items_suggests_per_page_topup():
    ev = evaluate_tool_result("fetch_url", _projection(total=3, per_item=3), True, {})
    assert "[数据状态: 不足]" in ev
    assert "per_page" in ev, "不足时要指引 per_page 补抓而不是换引擎瞎搜"


def test_long_unstructured_fragment_no_longer_claims_sufficient():
    frag = "正文片段" * 1500  # 6000 字符, 无条目结构
    ev = evaluate_tool_result("fetch_url", frag, True, {})
    assert "数据已就绪" not in ev, "残片不得触发'别搜了'假信号"
    assert "不要再调工具" not in ev
    assert "已获取内容" in ev
    assert "不要因字符多就当数据充足" in ev


def test_raw_json_array_counted():
    text = json.dumps([{"name": f"lib{i}"} for i in range(8)])
    assert _count_fetched_items(text) == 8
    ev = evaluate_tool_result("fetch_url", text, True, {})
    assert "8 个具体条目" in ev


def test_hot_search_header_counted():
    text = "获取到 8 条热搜/榜单数据：\n  词A (热度:100)\n  词B (热度:90)"
    assert _count_fetched_items(text) == 8
    ev = evaluate_tool_result("fetch_url", text, True, {})
    assert "充足" in ev


def test_empty_result_still_flagged_insufficient():
    ev = evaluate_tool_result("fetch_url", "   ", True, {})
    assert "[数据状态: 不足]" in ev


def test_shown_lt_total_counts_shown_not_total():
    """投影头"共 30 条，展示前 3 条" → 按展示数 3 判（模型只能 grounding 看得见的条目），
    不得按源数据总数 30 判"充足"误导模型'别补抓'（2026-09-21 e2e 场景测试发现）"""
    text = (
        "[JSON 投影] 字段 'items' 共 30 条，展示前 3 条（源数据声明 total_count=128）\n"
        + "\n".join(
            f"{i}. full_name=owner{i}/repo{i} | stargazers_count={i * 10}" for i in range(3)
        )
    )
    assert _count_fetched_items(text) == 3
    ev = evaluate_tool_result("fetch_url", text, True, {})
    assert "[数据状态: 不足]" in ev
    assert "per_page" in ev, "只展示 3 条时应指引加大 per_page 补抓，而非按总数 30 判充足"


def test_default_projection_counts_shown_15():
    """默认投影（共 30 条，展示前 15 条）→ 语义计数 15（够数判充足，且不再说过头）"""
    text = (
        "[JSON 投影] 字段 'items' 共 30 条，展示前 15 条（源数据声明 total_count=128）\n"
        + "\n".join(
            f"{i}. full_name=owner{i}/repo{i} | stargazers_count={i * 10}" for i in range(15)
        )
    )
    assert _count_fetched_items(text) == 15
    ev = evaluate_tool_result("fetch_url", text, True, {})
    assert "[数据状态: 充足]" in ev
    assert "15 个具体条目" in ev
