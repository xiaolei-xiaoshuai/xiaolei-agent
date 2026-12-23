"""回归守卫: C1 result_summary 循环顺序 + 截断边界

根因: events.py result_summary 原循环把 content 放 key 循环里, content[0].text
为空串时整段落空退 str(result) 全量; _RESULT_CAP=120 太小; 截断标记用
`len(text) >= cap` 判恰好 cap 字误标。
修法: content list 迭代取首个非空 text → key 优先 data/text → str() 兜底;
cap 120→300; 记录截断前原长, 原长 > cap 才加 " […已截]"。
"""

import pytest

from core.multi_agent_v2.agents.subagent.events import result_summary, _RESULT_CAP


def test_content_list_text_first():
    """LLM 消息形态: content[0].text 优先于 data"""
    result = {
        "content": [{"text": "第一行答案", "type": "text"}],
        "data": "SHOULD_NOT_USE",
    }
    assert result_summary(True, result) == "第一行答案"


def test_content_empty_text_falls_back_to_key():
    """content[0].text 为空串时退 data/text (原 bug: 整段落空退 str(result) 全量)"""
    result = {
        "content": [{"text": "", "type": "text"}],
        "data": "fallback data",
    }
    assert result_summary(True, result) == "fallback data"


def test_content_missing_falls_back_to_text_key():
    """无 content 时退 text key (实际调用形态: 外层 dict 的 result 字段)"""
    result = {"text": "plain text", "data": "SHOULD_NOT_USE"}
    # text key 在 dict 内 — 无 content 时 key 循环先 data 再 text, data 为 str 优先
    # 守卫重点: 无 content 不 crash, 输出可预期
    out = result_summary(True, result)
    assert out in ("SHOULD_NOT_USE", "plain text"), f"实际: {out!r}"


def test_data_key_priority_over_text_when_no_content():
    """无 content 时 key 循环顺序 data 优先于 text (与实现一致, 锁定行为)"""
    result = {"text": "plain text", "data": "data value"}
    assert result_summary(True, result) == "data value"


def test_all_missing_falls_back_to_str():
    """全落空才 str() 兜底"""
    result = {"foo": "bar"}
    out = result_summary(True, result)
    assert out and "foo" in out and "bar" in out


def test_cap_is_300():
    """cap 提升到 300"""
    assert _RESULT_CAP == 300


def test_truncation_marker_only_when_over_cap():
    """原长 > cap 才加 " […已截]"; 恰好 cap 字不误标 (修 C1 边界)"""
    long_text = "x" * (_RESULT_CAP + 1)
    out = result_summary(True, long_text)
    assert out.endswith(" […已截]")

    exact_cap = "y" * _RESULT_CAP
    out2 = result_summary(True, exact_cap)
    assert not out2.endswith(" […已截]"), "恰好 cap 字不应误标截断"


def test_truncation_strips_multiline():
    """多行先压平再截断"""
    result = {"text": "line1\nline2\nline3"}
    out = result_summary(True, result)
    assert "\n" not in out
    assert "line1 line2 line3" in out


def test_empty_result_returns_label():
    """空结果按 success 返回 '完成' / '失败(无详情)'"""
    assert result_summary(True, None) == "完成"
    assert result_summary(False, None) == "失败(无详情)"
    assert result_summary(True, "") == "完成"


def test_dict_with_data_long_string_truncates():
    """data 为超长字符串时走 cap 截断 + 标记"""
    long_data = "z" * 500
    result = {"data": long_data}
    out = result_summary(True, result)
    assert out.endswith(" […已截]")
    assert len(out) > _RESULT_CAP  # 截断文本 + 标记
