"""回归: update_goal（带 ctx 副作用）不得进 ToolCache。

根因 (2026-09-21 真实场景 e2e 发现): update_goal(action=complete) 会置
ctx._agent_declared_complete（完成门前置状态）。它若进进程级 ToolCache
（60s TTL 内同参复用），第二次会话（-c 续接 / 同 REPL 进程）缓存命中 →
handler 被跳过 → 标志不置位 → 数据 grounding 完成门静默失效，假 ✅ 被放行
（实测: 同一脚本连跑两遍，第一遍 exit=data_reference_missing，第二遍
completed_with_answer — 正是缓存吞掉副作用）。

修复: tool_cache.WRITE_TOOLS 增加 "update_goal"（副作用工具名单）。
"""
import pytest

from core.multi_agent_v2.agents.tool_cache import ToolCache


def test_update_goal_not_cacheable():
    cache = ToolCache()
    assert cache._is_cacheable("update_goal") is False


@pytest.mark.asyncio
async def test_update_goal_set_get_noop_and_read_tools_still_cached():
    cache = ToolCache()
    args = {"action": "complete", "reason": "报告已生成"}
    await cache.set("update_goal", args, {"success": True, "result": {"ok": True}})
    assert await cache.get("update_goal", args) is None, "副作用工具命中缓存会丢 ctx 标志"
    # 对照: 纯读工具照常缓存（去重语义不回退）
    await cache.set("fetch_url", {"url": "https://example.com"}, {"success": True})
    assert await cache.get("fetch_url", {"url": "https://example.com"}) is not None
