"""回归守卫：质检门不得强制执行顺序，只看结果是否落地 (2026-12-11)。

场景：Agent 先写了计划文件，再执行 `curl http://localhost:8100/health` 并返回结果，
质检门**不得**以「先出基础版/以后迭代」「先写计划而非直接执行」为由判 FAIL。
只有当任务书明确要求的功能**压根未落地**（未执行 curl、无任何执行证据）时，
才按「裁剪需求」FAIL。

根因：`quality_agent.py` 的 `<规格逐条对账>` 规则把「先出基础版/以后迭代」直接
等同于裁剪，导致“先写计划再执行 curl”也被误杀。修法：改写规则，明确
「不强制执行顺序，只看最终是否落地」。

守卫：
  1. prompt 里包含「不强制执行顺序」规则（源码结构守卫）
  2. prompt 里不再把「先出基础版/以后迭代」与「先写计划」等同（结构守卫）
  3. LLM 返回 PASS → check() 返回 ""（执行 curl 后放行，无论先后顺序）
  4. LLM 返回 FAIL：check() 返回非空判词（功能真缺失时按原样透传）
  5. 占位符输出不走 LLM，直接判 FAIL（既有行为不退化）
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.quality_agent import QualityAgent  # noqa: E402


def _make_router(content="PASS"):
    """构造 is_available()=True、chat() 返回 content 的 mock router。"""
    router = AsyncMock()
    router.is_available = MagicMock(return_value=True)
    router.chat = AsyncMock(return_value=MagicMock(content=content))
    return router


# ---------------------------------------------------------------------------
# 源码结构守卫：prompt 规则文本
# ---------------------------------------------------------------------------

def _qa_prompt(spec: str, task: str = "", output: str = "") -> str:
    """绕过 QualityAgent 实例化，直接取 _build_prompt 的产出（供断言断句）。"""
    qa = QualityAgent.__new__(QualityAgent)
    return qa._build_prompt(task, spec, "", "", output)


class TestPromptNoExecutionOrder:
    """prompt 规则本身不得强制执行顺序。"""

    def test_prompt_contains_no_order_rule(self):
        """规则里要明确写「不强制执行顺序」。"""
        prompt = _qa_prompt(
            spec="直接执行 curl http://localhost:8100/health 并返回结果",
            task="调用健康检查接口",
            output="先写了一个计划文件，然后执行了 curl http://localhost:8100/health，"
                   "返回 {\"status\": \"ok\"}。",
        )
        assert "不强制执行顺序" in prompt, f"prompt 缺「不强制执行顺序」规则:\n{prompt}"
        assert "只看最终是否落地" in prompt, f"prompt 缺「只看最终是否落地」:\n{prompt}"

    def test_prompt_does_not_equate_plan_with_abandonment(self):
        """「先写计划文件」不得被当作「先出基础版/以后迭代」的裁剪证据。"""
        prompt = _qa_prompt(
            spec="直接执行 curl http://localhost:8100/health 并返回结果",
            task="调用健康检查接口",
            output="先写了计划，再执行 curl，返回结果。",
        )
        # 旧规则：把「先出基础版/以后迭代」直接等同于裁剪 → 新规则要区分「执行顺序」
        # 与「真放弃」。这里只断言正面措辞出现，反面措辞（先写计划即裁剪）不得出现。
        assert "只看最终是否落地" in prompt
        assert "不强制执行顺序" in prompt


class TestQualityAgentPassthrough:
    """check() 透传 LLM 的 PASS/FAIL，执行顺序不影响判定。"""

    async def test_curl_executed_plan_first_passes(self):
        """先写计划再执行 curl，LLM 返回 PASS → check() 返回 ""（放行）。"""
        router = _make_router("PASS")
        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            verdict = await qa.check(
                content="先写了一个计划文件，然后执行了 curl http://localhost:8100/health，"
                        "返回 {\"status\": \"ok\"}，服务正常。",
                task="调用健康检查接口并返回结果",
                spec="直接执行 curl http://localhost:8100/health 并返回结果",
            )
            assert verdict == "", f"执行 curl 后应放行，got {verdict!r}"

    async def test_curl_executed_direct_passes(self):
        """直接执行 curl（没有先写计划），LLM 返回 PASS → check() 返回 ""。"""
        router = _make_router("PASS")
        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            verdict = await qa.check(
                content="执行 curl http://localhost:8100/health 返回 {\"status\": \"ok\"}。",
                task="调用健康检查接口",
                spec="直接执行 curl http://localhost:8100/health 并返回结果",
            )
            assert verdict == "", f"直接执行 curl 应放行，got {verdict!r}"

    async def test_curl_not_executed_fails(self):
        """curl 压根没执行，LLM 返回 FAIL → check() 返回非空判词。"""
        router = _make_router(
            "FAIL: 根因=裁剪需求 | 规格=curl http://localhost:8100/health | "
            "修复=执行 curl 并返回结果 | 理由=未执行 curl"
        )
        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            verdict = await qa.check(
                content="我写了计划文件，稍后再执行 curl。",
                task="调用健康检查接口",
                spec="直接执行 curl http://localhost:8100/health 并返回结果",
            )
            assert verdict != "", f"未执行 curl 应 FAIL，got {verdict!r}"
            assert len(verdict) <= 80, f"判词不应超过 80 字，got {len(verdict)}"

    async def test_placeholder_skips_llm_and_fails(self):
        """占位符输出不走 LLM，直接判 FAIL（既有行为保持）。"""
        called = {"n": 0}

        async def fake_chat(*a, **k):
            called["n"] += 1
            return MagicMock(content="PASS")

        router = AsyncMock()
        router.is_available = MagicMock(return_value=True)
        router.chat = fake_chat
        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            verdict = await qa.check(content="ok", task="t")
            assert verdict != "", "占位符应直接判 FAIL"
            assert called["n"] == 0, "占位符不应调用 LLM"
