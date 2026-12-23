"""回归守卫: C9 fetch_url 执行层 per-session LRU 去重

根因: 同 URL 在会话内被模型反复 fetch_url, 执行层无去重, 每次都重新发 HTTP
请求, TUI 刷屏 + 浪费配额。修法: tool_executor 为 fetch_url 注入 _session_id,
tool_registry._fetch_url_dedup_check per-session LRU (32 条/会话), 命中直接
短路返回占位串, 不再发 HTTP。
"""

import pytest


def test_dedup_check_hit_returns_placeholder():
    """同 session 同 URL 第二次命中 → 返回占位串"""
    from core.multi_agent_v2.tools.tool_registry import _fetch_url_dedup_check, _fetch_url_dedup
    _fetch_url_dedup.clear()
    # 第一次: 未命中, 记账
    r1 = _fetch_url_dedup_check("https://example.com/page", "sid_test")
    assert r1 is None, "首次抓取应记账返回 None"
    # 第二次: 命中
    r2 = _fetch_url_dedup_check("https://example.com/page", "sid_test")
    assert r2 is not None and "已去重" in r2, f"重复 URL 应返回去重占位串: {r2!r}"


def test_dedup_check_different_sessions_independent():
    """不同 session 同 URL 互相独立"""
    from core.multi_agent_v2.tools.tool_registry import _fetch_url_dedup_check, _fetch_url_dedup
    _fetch_url_dedup.clear()
    _fetch_url_dedup_check("https://example.com/page", "sid_A")
    r = _fetch_url_dedup_check("https://example.com/page", "sid_B")
    assert r is None, "不同 session 互不影响"


def test_dedup_check_no_session_global_bucket():
    """无 session_id → 走全局桶 (sid=''), 不影响 session 分桶"""
    from core.multi_agent_v2.tools.tool_registry import _fetch_url_dedup_check, _fetch_url_dedup
    _fetch_url_dedup.clear()
    _fetch_url_dedup_check("https://example.com/g", "")
    # 再次命中全局桶
    r = _fetch_url_dedup_check("https://example.com/g", "")
    assert r is not None, "无 session 时全局桶应去重"


def test_dedup_lru_eviction_at_cap():
    """超 cap 32 条 → LRU 淘汰最旧条目"""
    from core.multi_agent_v2.tools.tool_registry import _fetch_url_dedup, _fetch_url_dedup_check
    _fetch_url_dedup.clear()
    # 插入 33 条不同 URL, 第 1 条应被淘汰
    for i in range(33):
        _fetch_url_dedup_check(f"https://example.com/{i}", "sid_lru")
    bucket = _fetch_url_dedup["sid_lru"]
    assert len(bucket) <= 32, f"超出 cap 应淘汰, 实际 {len(bucket)}"
    # 第 0 条已淘汰, 重新插入应未命中
    r = _fetch_url_dedup_check("https://example.com/0", "sid_lru")
    assert r is None, "被淘汰的 URL 重新插入应未命中"


def test_executor_injects_session_id_for_fetch_url():
    """tool_executor 为 fetch_url 注入 _session_id"""
    import inspect
    import core.multi_agent_v2.agents.tool_executor as te
    src = inspect.getsource(te._execute_tool_call_impl)
    assert "fetch_url" in src and "_session_id" in src, \
        "_execute_tool_call_impl 应对 fetch_url 注入 _session_id"
