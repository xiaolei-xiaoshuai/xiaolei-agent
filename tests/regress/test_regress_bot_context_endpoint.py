# tests/regress/test_regress_bot_context_endpoint.py
"""bot 面板「详情」三项（系统提示词/技能/记忆）真数据接口守卫（2026-11-24）。

根因：前端详情区长期显示「暂未开放 / 后端未接」灰行，但后端早有数据源
（prompts/system/base.txt、插件 skill facet、user_profile facts/preferences），
只是没接出来。新增 `GET /api/extensions/bot-context` 聚合摘要替换占位。

守卫：
1. bot_context() 三项结构齐全；系统提示词取真文件（bytes>0 / lines>0）；
2. skills 来自 list_plugins 的 skill facet（不造数）；memory 取 user_profile 真计数；
3. recent 条目取 dict 的 content（不是 Python dict 原文）；
4. 路由挂上（/api/extensions/bot-context）；
5. 异常降级：数据源全挂也不抛异常、结构仍齐全。
"""

from unittest.mock import patch

from api import extensions


def test_bot_context_shape_and_real_sources():
    r = extensions.bot_context("default_user")
    assert set(r) == {"system_prompt", "skills", "memory"}

    sp = r["system_prompt"]
    assert sp["available"] is True
    assert sp["chars"] > 0 and sp["lines"] > 0
    assert sp["path"] == "prompts/system/base.txt"

    sk = r["skills"]
    assert isinstance(sk["total"], int) and sk["total"] >= 0
    assert isinstance(sk["names"], list)

    mem = r["memory"]
    assert isinstance(mem["facts"], int) and isinstance(mem["preferences"], int)
    assert isinstance(mem["recent"], list)
    # recent 必须是人读的 content，不能是 "{'content': ...}" 的 dict 原文
    for row in mem["recent"]:
        assert not row.startswith("{"), f"recent 含 dict 原文: {row[:60]}"


def test_bot_context_skills_from_plugin_facets():
    """skills 数 = list_plugins 里 facet 含 skill 的插件数（不凭空造）。"""
    fake = {"plugins": [
        {"name": "a", "facets": ["skill", "tool"]},
        {"name": "b", "facets": ["mcp"]},
        {"name": "c", "facets": ["skill"]},
    ]}
    with patch.object(extensions, "list_plugins", return_value=fake):
        r = extensions.bot_context("default_user")
    assert r["skills"]["total"] == 2
    assert r["skills"]["names"] == ["a", "c"]


def test_bot_context_degrades_when_sources_fail():
    """数据源全挂 → 逐项降级，不抛异常，结构仍齐全。"""
    with patch.object(extensions, "list_plugins", side_effect=RuntimeError("boom")), \
         patch("core.memory.user_profile.get_user_profile", side_effect=RuntimeError("boom")), \
         patch.object(extensions, "_REPO_ROOT", extensions._REPO_ROOT / "__nonexistent__"):
        r = extensions.bot_context("default_user")
    assert set(r) == {"system_prompt", "skills", "memory"}
    assert r["system_prompt"]["available"] is False
    assert r["skills"]["total"] == 0 and "note" in r["skills"]
    assert r["memory"]["facts"] == 0 and "note" in r["memory"]


def test_route_mounted():
    """路由必须挂在 /api/extensions/bot-context。"""
    from api.routes.session_adapter import router

    paths = {getattr(r, "path", "") for r in router.routes}
    assert "/api/extensions/bot-context" in paths
