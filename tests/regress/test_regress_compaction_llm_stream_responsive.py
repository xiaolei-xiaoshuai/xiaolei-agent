"""P1 回归守卫: LLM 压缩走「流式 + T4 看门狗」而非「非流式 + 单一总超时」

根因 (2026-10-07, 用户核心判断):
- 旧 _llm_summarize 调 router.chat() 非流式 + asyncio.wait_for(60s)。
  非流式在模型"思考期"零 token 产出, "还在想" 与 "没响应" 在计时器眼里
  无法区分, 60s 一到必判死 → 本地思考型模型 (bonsai ~16.75 t/s + thinking)
  几乎必然降级模板摘要, 语义层丢失、工具反复空转。
- 用户判: "不是时间问题, 是'有没有响应'问题"。

修后契约 (本守卫锁死, 见 执行报告 2026-10-07):
1. _llm_summarize 调 router.chat_structured_stream (流式, 内置 _accumulate_stream
   看门狗 XIAOLEI_STREAM_STALL_TIMEOUT, 默认 30s 无新 chunk 即 abort), 不再
   router.chat 非流式 + 60s wait_for。
2. 流式正常出字 (LLMResponse.is_mock=False, content 有实质) → 返回 LLM 语义摘要,
   而非模板 (不含 [上下文压缩] 模板标记)。
3. 流式卡死/全挂 (is_mock=True) → 降级 generate_compaction_summary 模板,
   模板带 [上下文压缩] 标记。
4. content 为空 → 同样降级模板。

mock 契约 (LLMResponse.content / .is_mock 字段, llm_backend L389-402 已核):
  - router.chat_structured_stream 是 LLMRouter 代理方法 (L1755), 返回 LLMResponse。
  - 直接单测 _llm_summarize 私有方法, patch core.engine.llm_backend.get_llm_router。
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
from core.engine.llm_backend import LLMResponse


def _mgr() -> ContextBudgetManager:
    return ContextBudgetManager(
        window_token_budget=12000, compact_trigger_ratio=0.85,
        max_context_chars=999999, safety_margin=0,
        sliding_window_turns=16,
    )


def _entries():
    return [
        {"tool_call": {"name": "read_file", "arguments": {"path": "a.py"}},
         "result": "def foo(): pass", "success": True},
        {"tool_call": {"name": "execute_shell", "arguments": {"cmd": "ls"}},
         "result": "a.py b.py", "success": True},
    ]


def _fake_router(resp: LLMResponse) -> SimpleNamespace:
    # is_available 是同步方法 (LLMRouter L1763: def is_available(self) -> bool),
    # 不能用 AsyncMock; 只有 chat_structured_stream 是 async。
    return SimpleNamespace(
        is_available=lambda: True,
        chat_structured_stream=AsyncMock(return_value=resp),
    )


class TestLLMStreamSuccessKeepsSemantic:
    def test_streaming_success_returns_llm_not_template(self):
        """流式正常出字 → 返回 LLM 语义摘要 (不含 [上下文压缩] 模板标记)。"""
        mgr = _mgr()
        semantic = ("Goal: 修复压缩超时。Progress: 已改 context_budget 走流式。"
                    "Key findings: 看门狗 30s。Files: context_budget.py。")
        with patch("core.engine.llm_backend.get_llm_router",
                   return_value=_fake_router(LLMResponse(content=semantic, is_mock=False))):
            out = asyncio.run(mgr._llm_summarize(_entries(), "修复压缩"))
        assert out == semantic
        assert "[上下文压缩]" not in out


class TestLLMStreamStallFallsBackToTemplate:
    def test_mock_response_falls_back_to_template(self):
        """流式卡死/全挂 (is_mock=True) → 降级模板, 带 [上下文压缩] 标记。"""
        mgr = _mgr()
        with patch("core.engine.llm_backend.get_llm_router",
                   return_value=_fake_router(LLMResponse(content="[LLM_MOCK] 流式调用失败",
                                                          is_mock=True))):
            out = asyncio.run(mgr._llm_summarize(_entries(), "修复压缩"))
        assert "[上下文压缩]" in out
        assert "[LLM_MOCK]" not in out


    def test_empty_content_falls_back_to_template(self):
        """content 为空 (即使 is_mock=False) → 同样降级模板。"""
        mgr = _mgr()
        with patch("core.engine.llm_backend.get_llm_router",
                   return_value=_fake_router(LLMResponse(content="", is_mock=False))):
            out = asyncio.run(mgr._llm_summarize(_entries(), "修复压缩"))
        assert "[上下文压缩]" in out


class TestNoRouterStillTemplate:
    def test_unavailable_router_falls_back(self):
        """router.is_available()=False → 不调 LLM, 直接模板 (回归既有行为)。"""
        mgr = _mgr()
        fake = SimpleNamespace(is_available=lambda: False,
                               chat_structured_stream=AsyncMock())
        with patch("core.engine.llm_backend.get_llm_router", return_value=fake):
            out = asyncio.run(mgr._llm_summarize(_entries(), "修复压缩"))
        assert "[上下文压缩]" in out
        fake.chat_structured_stream.assert_not_called()


class TestNotCallingLegacyNonStreamChat:
    def test_does_not_use_non_streaming_chat(self):
        """核心契约: 不再走 router.chat 非流式路径 (那才是要修掉的 60s 死锁根因)。"""
        mgr = _mgr()
        fake = _fake_router(LLMResponse(content="semantic summary goal progress",
                                        is_mock=False))
        with patch("core.engine.llm_backend.get_llm_router", return_value=fake):
            asyncio.run(mgr._llm_summarize(_entries(), "修复压缩"))
        # chat_structured_stream 被调一次; 且 fake 上根本没有 .chat 属性被用
        fake.chat_structured_stream.assert_awaited_once()
        assert not hasattr(fake, "chat") or fake.chat is None or "chat" not in dir(fake)
