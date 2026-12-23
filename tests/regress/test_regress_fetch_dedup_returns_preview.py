"""回归守卫: fetch_url 去重命中附前次数据摘录 + 命中≥2次硬停指令

根因 (2026-10-19 百度热搜事故, session 1ab39eb9):
_fetch_url_dedup_check 命中时只返回空占位串 "[已去重] ... 直接复用前次结果",
不带任何前次数据。LLM 收到后手里无数据可用, 只能反复重新 fetch → 死循环
→ 被 middlewares.py Layer 5 "文件写入 10 次" 硬杀, 交付物走回退路径。

修复位置: core/multi_agent_v2/tools/tool_registry.py
  - _fetch_url_dedup 值从 True 改为 {"preview", "hits"} dict
  - 新增 _fetch_url_dedup_register(): 首次抓取成功后记账并保存结果预览
  - _fetch_url_dedup_check(): 命中且 preview 非空 → 附摘录 + "不要再 fetch" 指令;
    命中 ≥2 次 (hits ≥ 2) → 升级为 "立即停止 fetch" 硬停指令
"""

import pytest


def _clear_dedup():
    from core.multi_agent_v2.tools.tool_registry import _fetch_url_dedup
    _fetch_url_dedup.clear()


def test_second_hit_includes_preview_when_100_chars():
    """首次记账 + preview 有内容时，第二次命中返回串含 '前次结果（摘录）' 和 '不要' fetch 指令"""
    from core.multi_agent_v2.tools.tool_registry import (
        _fetch_url_dedup_check,
        _fetch_url_dedup_register,
    )
    _clear_dedup()
    url = "https://example.com/hot"
    # 首次: 未命中，记账
    r1 = _fetch_url_dedup_check(url, "sid_preview")
    assert r1 is None, "首次抓取应未命中返回 None"
    # 记账后保存预览（模拟 _handle_fetch_url 成功后调用 register）
    _fetch_url_dedup_register(url, "sid_preview", "热搜第1名：某事件 热度:98234\n热搜第2名：某话题 热度:72100")
    # 第二次命中：应包含摘录 + 不要 fetch 指令
    r2 = _fetch_url_dedup_check(url, "sid_preview")
    assert r2 is not None, "第二次命中应返回占位串"
    assert "前次结果（摘录）" in r2, f"命中串应含 '前次结果（摘录）': {r2!r}"
    assert "热搜第1名" in r2, f"命中串应含实际预览数据: {r2!r}"
    assert "不要" in r2, f"命中串应含 '不要' fetch 指令: {r2!r}"
    assert "fetch" in r2, f"命中串应含 'fetch' 指令关键词: {r2!r}"


def test_third_hit_triggers_hard_stop():
    """同一 URL 去重命中 ≥2 次（第 3 次 fetch）→ 返回串含 '立即停止' 硬停指令"""
    from core.multi_agent_v2.tools.tool_registry import (
        _fetch_url_dedup_check,
        _fetch_url_dedup_register,
    )
    _clear_dedup()
    url = "https://example.com/hardstop"
    # 首次: 未命中
    r1 = _fetch_url_dedup_check(url, "sid_hard")
    assert r1 is None
    _fetch_url_dedup_register(url, "sid_hard", "数据条目A: 某热搜词 (热度:500)")
    # 第二次命中 (hits=1)
    r2 = _fetch_url_dedup_check(url, "sid_hard")
    assert r2 is not None
    assert "立即停止" not in r2, f"第二次命中（hits=1）不应触发硬停: {r2!r}"
    # 第三次 fetch → 去重命中 hits=2 → 硬停
    r3 = _fetch_url_dedup_check(url, "sid_hard")
    assert r3 is not None, "第三次命中应返回占位串"
    assert "立即停止" in r3, f"第三次命中（hits=2）应含 '立即停止' 硬停指令: {r3!r}"
    assert "不要再调用 fetch_url" in r3, f"硬停串应含 '不要再调用 fetch_url': {r3!r}"


def test_preview_capped_at_500_chars():
    """前次结果 10000 字 → 摘录上限约 500 字，命中串长度受控"""
    from core.multi_agent_v2.tools.tool_registry import (
        _fetch_url_dedup_check,
        _fetch_url_dedup_register,
        _FETCH_URL_DEDUP_PREVIEW_LEN,
    )
    _clear_dedup()
    url = "https://example.com/longdata"
    r1 = _fetch_url_dedup_check(url, "sid_long")
    assert r1 is None
    long_text = "X" * 10000
    _fetch_url_dedup_register(url, "sid_long", long_text)
    # 验证 preview 被截断
    r2 = _fetch_url_dedup_check(url, "sid_long")
    assert r2 is not None
    # 命中串中含的实际摘录长度不应超过 _FETCH_URL_DEDUP_PREVIEW_LEN + 少量结构文本
    # 粗略断言：串长度远小于原始 10000 字 + 大量开销
    assert len(r2) < _FETCH_URL_DEDUP_PREVIEW_LEN + 300, (
        f"命中串总长度 {len(r2)} 超出预期（preview 上限 {_FETCH_URL_DEDUP_PREVIEW_LEN}），"
        "preview 未被截断"
    )
    # 精确：preview 部分正好是前 500 个 X
    expected_preview = "X" * _FETCH_URL_DEDUP_PREVIEW_LEN
    assert expected_preview in r2, "preview 应被截断为前 500 字"
    assert "X" * (_FETCH_URL_DEDUP_PREVIEW_LEN + 1) not in r2, (
        "preview 超过 500 字上限，截断未生效"
    )


def test_session_independence_preserved():
    """不同 session 去重记录互不影响（与现有 test_regress_0009 行为一致）"""
    from core.multi_agent_v2.tools.tool_registry import (
        _fetch_url_dedup_check,
        _fetch_url_dedup_register,
    )
    _clear_dedup()
    url = "https://example.com/iso"
    # session A 已记账并有预览
    r_a1 = _fetch_url_dedup_check(url, "sid_A")
    assert r_a1 is None
    _fetch_url_dedup_register(url, "sid_A", "session A 数据")
    # session B 第一次见该 URL → 未命中
    r_b = _fetch_url_dedup_check(url, "sid_B")
    assert r_b is None, "session B 首次见该 URL 应未命中（session 隔离）"
    # session B 记账后 session A 不受影响
    _fetch_url_dedup_register(url, "sid_B", "session B 数据")
    r_a2 = _fetch_url_dedup_check(url, "sid_A")
    assert r_a2 is not None
    assert "session A 数据" in r_a2, f"session A 命中串应含 session A 的 preview: {r_a2!r}"
    r_b2 = _fetch_url_dedup_check(url, "sid_B")
    assert r_b2 is not None
    assert "session B 数据" in r_b2, f"session B 命中串应含 session B 的 preview: {r_b2!r}"


def test_placeholder_still_contains_dedup_marker():
    """命中串必须保留 '已去重' 标记词（兼容现有 test_regress_0009 断言）"""
    from core.multi_agent_v2.tools.tool_registry import (
        _fetch_url_dedup_check,
        _fetch_url_dedup_register,
    )
    _clear_dedup()
    url = "https://example.com/marker"
    _fetch_url_dedup_check(url, "sid_marker")  # 首次
    _fetch_url_dedup_register(url, "sid_marker", "数据内容")
    r2 = _fetch_url_dedup_check(url, "sid_marker")
    assert r2 is not None
    assert "已去重" in r2, f"命中串必须保留 '已去重' 标记词: {r2!r}"
    r3 = _fetch_url_dedup_check(url, "sid_marker")
    assert r3 is not None
    # 硬停串不要求含 "已去重"，但不得出现"非已去重"语义 — 只做行为确认
    # 硬停串中不含 "已去重" 也正常（是升级态），这里不断言 r3 含 "已去重"
