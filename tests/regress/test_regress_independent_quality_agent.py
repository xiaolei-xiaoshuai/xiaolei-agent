"""回归守卫: Item 5 架构级独立质检 Agent (QualityAgent) (2026-12-04)

QC 从执行者 ReAct 循环物理分离：

- `QualityAgent` 是独立的类，不在 `react_core.py` 的 ReAct 循环内，
  不继承 `WorkAgent`，不依赖执行者的 `RunContext`。
- 独立 LLM 调用：只发 QC 相关的 system+user 消息，消息上下文**不含**
  执行者的 ReAct 轮次历史（思考、工具调用、子代理交互等）。
- 可配置独立的 LLM provider（`XIAOLEI_QC_LLM_PROVIDER` env），未配置时
  回退默认 router。
- 返回契约：`""` 表示 PASS，非空字符串表示 FAIL 判词（截断到 80 字）。
"""

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# QualityAgent 不导入 react_core（避免循环依赖），本守卫只导入 quality_agent 本身
from core.multi_agent_v2.agents.quality_agent import (
    QualityAgent,
    _is_placeholder_answer,
)


def _make_router(content="PASS"):
    """构造一个 is_available()=True、chat() 返回 content 的 mock router。"""
    router = AsyncMock()
    router.is_available = MagicMock(return_value=True)
    router.chat = AsyncMock(return_value=MagicMock(content=content))
    return router


class TestQualityAgentIndependence:
    """QualityAgent 可独立实例化，不依赖 react_core 的 ReAct 上下文。"""

    def test_does_not_import_react_core(self):
        """quality_agent 模块不得 import react_core（避免循环依赖）。

        只检查真正的 import/from 语句，不误杀 docstring 里的文本引用。
        """
        import re

        import core.multi_agent_v2.agents.quality_agent as qa_mod

        src = open(qa_mod.__file__).read()
        bad_imports = re.findall(
            r"^\s*(?:import|from)\s+[\w.]*react_core[\w.]*", src, re.MULTILINE
        )
        assert not bad_imports, f"quality_agent 不得 import react_core: {bad_imports}"
        qa = QualityAgent()
        assert qa is not None
        # 未设 env 时 provider_name 为空，回退默认 router
        assert qa.provider_name == ""

    def test_provider_name_from_env(self):
        os.environ["XIAOLEI_QC_LLM_PROVIDER"] = "qc-provider"
        try:
            qa = QualityAgent()
            assert qa.provider_name == "qc-provider"
        finally:
            os.environ.pop("XIAOLEI_QC_LLM_PROVIDER", None)

    @pytest.mark.parametrize(
        "text",
        ["", "   ", "ok", "完成", "已完成", "TODO", "待补充", "n/a", "none", "null"],
    )
    def test_placeholder_deterministic_fail_no_llm(self, text):
        """空/占位符直接判 FAIL，不走 LLM（确定性，不消耗调用）。"""
        assert _is_placeholder_answer(text) is True

    @pytest.mark.parametrize(
        "text",
        [
            "有一段真实内容，不是占位符",
            "def run():\n    return 1",
            "计算器已实现，支持加减乘除",
        ],
    )
    def test_real_content_not_placeholder(self, text):
        assert _is_placeholder_answer(text) is False


class TestQualityCheckContract:
    """check() 返回 "" 表示 PASS，非空表示 FAIL 判词（≤80 字）。"""

    async def test_pass_returns_empty_string(self):
        router = _make_router("PASS")
        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            verdict = await qa.check(
                content="这是一段完整的交付物内容",
                task="实现一个计算器",
            )
            assert verdict == "", f"PASS 应返回空字符串，got {verdict!r}"
            assert router.chat.await_count == 1

    async def test_fail_returns_verdict_under_80_chars(self):
        router = _make_router("FAIL: 根因=缺功能 | 理由=缺少 --dry 参数")
        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            verdict = await qa.check(content="def run(): pass", task="实现 --dry")
            assert verdict != "", f"FAIL 应返回非空判词，got {verdict!r}"
            assert len(verdict) <= 80, f"判词不应超过 80 字，got {len(verdict)}"

    async def test_messages_contain_only_one_user_message_no_react_history(self):
        """QC 只发一条 user 消息，不含执行者的 ReAct 轮次历史。"""
        captured = {}

        async def fake_chat(messages, temperature=None, max_tokens=None):
            captured["messages"] = list(messages)
            return MagicMock(content="PASS")

        router = AsyncMock()
        router.is_available = MagicMock(return_value=True)
        router.chat = fake_chat

        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            await qa.check(
                content="输出内容",
                task="任务描述",
                evidence="验证器事实",
                spec="规格清单项",
                history="历史打回原因",
            )

        msgs = captured["messages"]
        assert len(msgs) == 1, f"应只发一条 user 消息，got {len(msgs)}"
        assert msgs[0]["role"] == "user"
        body = msgs[0]["content"]
        # 执行者 ReAct 轮次历史的标志词不得出现在 QC 消息中。
        # （QC 框架本身会提到 "ReAct 循环"/"工具调用" 作为判定依据，
        # 那些属于框架文本，不是执行者历史；这里只拒真正的历史标记。）
        for kw in ("think:", "观察:", "工具返回:", "子代理返回", "react_depth", "轮次"):
            assert kw not in body, f"QC 消息不应含执行者历史关键字 {kw!r}"

    async def test_router_unavailable_returns_empty(self):
        """router 不可用时应放行（返回空），不阻塞执行者。"""
        router = _make_router("PASS")
        router.is_available = MagicMock(return_value=False)
        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            verdict = await qa.check(content="x", task="t")
            assert verdict == "", "router 不可用时应返回空"

    async def test_placeholder_skips_llm_call(self):
        """占位符直接判 FAIL，不应调用 LLM。"""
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

    @pytest.mark.parametrize(
        "llm_content,expect_empty",
        [
            ("PASS", True),
            ("PASS — 正文详实，要点齐全", True),
            ("FAIL: 缺功能 | 理由=...", False),
            ("fail: 未验证", False),  # 大小写不敏感（check 内做了 .upper()）
        ],
    )
    async def test_pass_fail_prefix_parsing(self, llm_content, expect_empty):
        router = _make_router(llm_content)
        with patch(
            "core.multi_agent_v2.agents.quality_agent.get_llm_router",
            return_value=router,
        ):
            qa = QualityAgent()
            verdict = await qa.check(content="x", task="t")
            if expect_empty:
                assert verdict == "", f"{llm_content!r} 应放行，got {verdict!r}"
            else:
                assert verdict != "", f"{llm_content!r} 应返回判词，got {verdict!r}"
