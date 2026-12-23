"""回归守卫: C10 result_summary 分档 cap — 按工具名差异化截断

根因: C1 把 _RESULT_CAP 提到 300 对所有工具统一截断; web_search 结果信息密度高
适合 400 字符, read_file/execute_shell 结果量大适合 200 字符。
修法: _RESULT_CAP_BY_TOOL dict 分档; result_summary(success, result, tool_name="")
按 tool_name 取对应 cap, 空 tool_name 走默认 _RESULT_CAP=300。

守卫策略: 直接调 result_summary, 断言各工具分档 cap 行为正确。
"""
from core.multi_agent_v2.agents.subagent.events import (
    result_summary,
    _RESULT_CAP,
    _RESULT_CAP_BY_TOOL,
)


def test_cap_dict_has_expected_tools():
    """_RESULT_CAP_BY_TOOL 应含预期工具"""
    for tool in ("web_search", "fetch_url", "read_file", "execute_shell"):
        assert tool in _RESULT_CAP_BY_TOOL, f"{tool} 应在分档 cap 表中"


def test_web_search_cap_is_400():
    assert _RESULT_CAP_BY_TOOL["web_search"] == 400


def test_read_file_cap_is_200():
    assert _RESULT_CAP_BY_TOOL["read_file"] == 200


def test_result_summary_uses_tool_specific_cap():
    """web_search 结果 350 字符 → 不截断 (cap=400), 同一文本 read_file → 截断 (cap=200)"""
    # 350 字符文本
    text = "A" * 350
    # web_search cap=400: 不截断
    r1 = result_summary(True, text, tool_name="web_search")
    assert "…已截" not in r1, "350 字符 web_search (cap=400) 不应截断"
    assert len(r1) == 350

    # read_file cap=200: 截断
    r2 = result_summary(True, text, tool_name="read_file")
    assert "…已截" in r2, f"350 字符 read_file (cap=200) 应截断: {r2!r}"
    assert len(r2) < 350


def test_result_summary_no_tool_name_uses_default():
    """空 tool_name → 默认 cap=300"""
    text = "B" * 350
    r = result_summary(True, text, tool_name="")
    assert "…已截" in r, "350 字符默认 cap=300 应截断"


def test_result_summary_unknown_tool_uses_default():
    """未分档的工具 → 默认 cap"""
    text = "C" * 350
    r = result_summary(True, text, tool_name="some_unknown_tool")
    assert "…已截" in r, f"未分档工具应用默认 cap=300, 实际: {r!r}"


def test_dict_result_with_tool_cap():
    """dict result (content[0].text 形态) 也走分档 cap"""
    long_text = "D" * 350
    result = {"content": [{"text": long_text}]}
    # web_search cap=400: 不截断
    r1 = result_summary(True, result, tool_name="web_search")
    assert "…已截" not in r1, f"dict content text web_search cap=400 不应截断: {r1!r}"

    # read_file cap=200: 截断
    r2 = result_summary(True, result, tool_name="read_file")
    assert "…已截" in r2, "dict content text read_file cap=200 应截断"
