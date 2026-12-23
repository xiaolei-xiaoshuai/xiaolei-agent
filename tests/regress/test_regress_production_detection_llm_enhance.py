"""回归: 方案⑦-1 产出型判定 — LLM 增强 + 关键词兜底 (单一来源)。

根因 (plan ⑦): 五道完成门靠 _PRODUCTION_KEYWORDS 词表判"产出型任务",
LLM 换个说法 ("帮我整一份 xx" / "搞个报告") 就漏判 → 数据 grounding 门整条失效 → 假完成。
加固: 关键词未命中且任务 ≥20 字时, 走 LLM 结构化判定 (router.chat, 8s 超时),
LLM 失败/超时/无 router → 降级纯关键词 (现状行为, 绝不阻塞主流程)。

守卫目标 (hermetic, 纯函数 + mock router):
  1) 关键词命中 → True (不发 LLM, 缓存)
  2) 关键词未命中 + 任务 <20 字 → False (省 LLM 调用)
  3) LLM 增强 (_is_production_task_impl async): 答"是" → True; 答"否" → False
  4) LLM 失败/无 router → 降级关键词路径 (不阻塞, 不回归)
  5) 缓存: 同一 task 只判一次 (防循环内重复 LLM 调用)
  6) _is_production_task_sync: 纯关键词镜像 (纯函数路径用)
  7) _data_reference_gate: 内部走 _is_production_task (产出型判定单一来源)
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch, AsyncMock

import asyncio
import pytest

from core.multi_agent_v2.agents import react_core as rc
import core.engine.llm_backend as llm_backend


def _ctx(task):
    return SimpleNamespace(task_description=task, tool_results=[],
                          final_answer="", exit_reason="",
                          _is_subagent=False, forced_instructions="")


def _patch_router(fake_router):
    """patch 模块内部名字 (react_core 内 from-import 绑定), 非源模块.

    react_core.py 内部是 `from core.engine.llm_backend import get_llm_router`
    (deferred import 在函数体内), 实际调用的是 llm_backend 模块的函数对象 —
    用 patch.object(llm_backend, ...) 才能拦住 react_core 侧的调用。
    """
    return patch.object(llm_backend, "get_llm_router", return_value=fake_router)


# ── 单一来源常量 ────────────────────────────────────────────


def test_production_keywords_single_source():
    assert "写" in rc._PRODUCTION_KEYWORDS
    assert "报告" in rc._PRODUCTION_KEYWORDS
    assert "生成" in rc._PRODUCTION_KEYWORDS
    assert "report" in rc._PRODUCTION_KEYWORDS


# ── 关键词命中 (不发 LLM) ───────────────────────────────────


def test_kw_hit_returns_true_without_llm():
    ctx = _ctx("帮我写一份调研报告")  # "写" + "报告" 命中
    # 关键词已命中, 即使无 router 也返回 True (不依赖 LLM)
    assert rc._is_production_task(ctx) is True


def test_kw_miss_short_task_returns_false():
    ctx = _ctx("今天天气如何")  # 无产物关键词, <20 字 → False, 不发 LLM
    assert rc._is_production_task(ctx) is False


# ── LLM 增强 (async impl, 关键词未命中 + ≥20 字) ───────────


@pytest.mark.asyncio
async def test_llm_yes_produces_true():
    ctx = _ctx("帮我整一份用户反馈汇总, 把散落在各处的记录归拢到一起, 不用太正式")
    fake = MagicMock(); fake.is_available.return_value = True
    fake.chat = AsyncMock(return_value="是")
    with _patch_router(fake):
        assert await rc._is_production_task_impl(ctx) is True


# 用例须用"关键词未命中"的任务, 否则命中词表先返回 True (缓存语义, 不发 LLM)。
# 下面这个句子不含 写/创建/生成/报告/文件/保存/输出/修改/分析/查看/总结/整理/梳理/
# evaluate/summarize/页面/网页/py/html 等任何词表词 (A2 并集后的全部词类)。
# 2026-10-08: A2 并集后原句 (含"整理") 命中词表, 按本契约改选为现句。
_LL_MISS_TASK = "明天的天气适不适合出门散步, 你觉得怎么样"


@pytest.mark.asyncio
async def test_llm_no_produces_false():
    ctx = _ctx(_LL_MISS_TASK)
    fake = MagicMock(); fake.is_available.return_value = True
    fake.chat = AsyncMock(return_value="否")
    with _patch_router(fake):
        assert await rc._is_production_task_impl(ctx) is False
        assert fake.chat.call_count == 1, "关键词未命中时须发 LLM"


@pytest.mark.asyncio
async def test_llm_failure_degrades_to_keyword():
    ctx = _ctx(_LL_MISS_TASK)
    fake = MagicMock(); fake.is_available.return_value = True
    fake.chat = AsyncMock(side_effect=RuntimeError("LLM down"))
    with _patch_router(fake):
        assert await rc._is_production_task_impl(ctx) is False, "LLM 崩 → 降级关键词 (未命中 → False)"


@pytest.mark.asyncio
async def test_no_router_degrades_to_keyword():
    ctx = _ctx(_LL_MISS_TASK)
    with _patch_router(None):
        assert await rc._is_production_task_impl(ctx) is False, "无 router → 降级关键词"


# ── 缓存 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_production_result_cached_per_task():
    ctx = _ctx("帮我整一份用户反馈汇总, 把散落各处的记录归拢到一起, 不用太正式")
    fake = MagicMock(); fake.is_available.return_value = True
    fake.chat = AsyncMock(return_value="是")
    with _patch_router(fake):
        assert await rc._is_production_task_impl(ctx) is True
        assert await rc._is_production_task_impl(ctx) is True
        assert fake.chat.call_count == 1, "同 task 只发一次 LLM (缓存)"


# ── 同步镜像 (纯函数路径) ───────────────────────────────────


def test_sync_variant_is_keyword_only():
    assert rc._is_production_task_sync(_ctx("帮我写一份调研报告")) is True
    assert rc._is_production_task_sync(_ctx("今天天气如何")) is False


def test_data_reference_gate_uses_production_single_source():
    src = open("core/multi_agent_v2/agents/react_core.py", encoding="utf-8").read()
    assert "_is_production_task(ctx)" in src, "数据门产出型判定须走单一来源函数"
    assert "await _is_production_task(ctx)" not in src, \
        "gate 是同步纯函数, 不得 await (async 调用链已回退)"
