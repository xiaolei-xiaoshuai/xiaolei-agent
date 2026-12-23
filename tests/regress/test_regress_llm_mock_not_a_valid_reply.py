"""回归守卫: LLM 全后端不可用时的兜底占位响应不得被当"正常回答" (2026-10-19 修预存缺陷)。

## 修的是什么

LLM 后端全部挂掉 (限流/欠费/超时) 时, `llm_backend._chat_impl` 会返回
`LLMResponse(content="[LLM_MOCK] 系统正在处理您的请求...", is_mock=True)` 占位响应。
但 `chat_stream_compat` 把响应**压成 str** 时把 `is_mock` 标记丢了 (`_StreamReply`
只带了 `truncated`), 于是上层:

  · 把占位文本当普通回复 → 送进 `safe_parse_json` → 日志反复刷
    "JSON 修复失败: [LLM_MOCK] 系统正在处理您的请求......" (用户实测见过);
  · 更糟的是它不是空串, 绕过了"空响应 = LLM 失败"的防御, 可能被当成
    `final_answer` 直接交付给用户。

## 修法

1. `_StreamReply` 增加 `is_mock` 标记, `chat_stream_compat` 透传 `resp.is_mock`
   (结构化信息不再在 str 化时丢失);
2. `safe_parse_json` 对 `[LLM_MOCK]` 前缀直接返回 `{}` + debug 日志 (它不是
   "格式坏的 JSON", 而是"根本没有 JSON", 不该进修复流程刷 warning);
3. `ReActCoreMiddleware.on_llm_invoke` 在解析工具调用前识别占位响应, 收尾成
   结构化失败 (exit_reason=llm_error + 明确的"服务暂不可用"文案), 不再当回答。

守卫: 真驱动 `on_llm_invoke` (仅 stub 掉 router 的网络调用), hermetic, 不打外网。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.engine import llm_backend  # noqa: E402
from core.engine.llm_backend import LLMResponse, _StreamReply  # noqa: E402
from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware  # noqa: E402
from core.multi_agent_v2.tools.json_util import safe_parse_json  # noqa: E402


MOCK_TEXT = "[LLM_MOCK] 系统正在处理您的请求..."


# ── 1) 标记不再在 str 化时丢失 ────────────────────────────────────────────
class _FakeBackend:
    """只实现 chat_stream_compat 需要的两个方法, 不碰网络。"""

    def __init__(self, resp):
        self._resp = resp

    def get_model(self):
        return "mock-model"

    async def chat_structured_stream(self, messages, **kwargs):
        return self._resp

    async def chat_structured(self, messages, **kwargs):
        return self._resp


@pytest.mark.asyncio
async def test_stream_compat_propagates_is_mock():
    """chat_stream_compat 返回 str 时必须保留 is_mock 标记。"""
    router = llm_backend.LLMRouter()
    router.backend = _FakeBackend(LLMResponse(content=MOCK_TEXT, is_mock=True))
    out = await router.chat_stream_compat([{"role": "user", "content": "hi"}])
    assert out == MOCK_TEXT
    assert getattr(out, "is_mock", False) is True, (
        "is_mock 标记在 chat_stream_compat 里丢了 — 上层无法区分占位响应")


@pytest.mark.asyncio
async def test_stream_compat_real_reply_not_marked_mock():
    """真实回复的 is_mock 必须为 False (防误判把正常回复当服务不可用)。"""
    router = llm_backend.LLMRouter()
    router.backend = _FakeBackend(LLMResponse(content="真实回答", is_mock=False))
    out = await router.chat_stream_compat([{"role": "user", "content": "hi"}])
    assert out == "真实回答"
    assert getattr(out, "is_mock", False) is False


# ── 2) 占位文本不进 JSON 修复流程 ─────────────────────────────────────────
def test_safe_parse_json_skips_mock_without_warning(caplog):
    """[LLM_MOCK] 占位文本应直接返回 {}, 且不刷 'JSON 修复失败' warning。"""
    with caplog.at_level("WARNING", logger="core.multi_agent_v2.tools.json_util"):
        assert safe_parse_json(MOCK_TEXT) == {}
    assert not any("JSON 修复失败" in r.message for r in caplog.records), (
        f"占位文本仍触发 JSON 修复告警: {[r.message for r in caplog.records]}")


def test_safe_parse_json_normal_broken_json_still_warns(caplog):
    """对照: 真正格式坏掉的 JSON 仍要告警 (守卫不能把噪声豁免扩大到所有坏输入)。"""
    with caplog.at_level("WARNING", logger="core.multi_agent_v2.tools.json_util"):
        assert safe_parse_json("{这不是 JSON,,,") == {}
    assert any("JSON 修复失败" in r.message for r in caplog.records), (
        "真坏 JSON 的告警被误伤掉了")


# ── 3) 主循环: 占位响应收尾成"服务暂不可用", 不当回答 ──────────────────────
class _FakeRouter:
    model = "mock"

    def __init__(self, reply):
        self._reply = reply

    def is_available(self):
        return True

    async def chat_stream_compat(self, messages, **kwargs):
        return self._reply


def _mock_reply(text=MOCK_TEXT, is_mock=True):
    r = _StreamReply(text)
    r.is_mock = is_mock
    r.truncated = False
    return r


@pytest.mark.asyncio
async def test_react_core_treats_mock_reply_as_service_unavailable(monkeypatch, tmp_path):
    """占位响应 → 立即中断 + exit_reason=llm_error + 可操作的"服务暂不可用"文案。"""
    monkeypatch.setattr(llm_backend, "get_llm_router", lambda: _FakeRouter(_mock_reply()))
    monkeypatch.chdir(tmp_path)

    mw = ReActCoreMiddleware()
    ctx = RunContext("测试任务: 百度热搜分析")
    ctx._pending_messages = [{"role": "system", "content": "系统提示"}]
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    ctx._tool_cache = []

    await mw.on_llm_invoke(ctx)

    assert ctx.interrupted is True, "占位响应必须中断执行, 不能当正常回答继续"
    assert ctx.exit_reason == "llm_error", (
        f"占位响应应归为 llm_error, 实际 {ctx.exit_reason!r}")
    assert "服务暂不可用" in (ctx.last_error or ""), (
        f"应给出可操作的'服务暂不可用'文案, 实际 {ctx.last_error!r}")
    assert not ctx._pending_tool_calls, "占位响应不得被解析出工具调用"
    assert getattr(ctx, "_pending_reply", None) in (None, ""), (
        f"占位文本不得进入 _pending_reply (会被当回答交付): {ctx._pending_reply!r}")
    assert MOCK_TEXT not in ctx.knowledge_context, (
        "占位文本不得写进 knowledge_context")


@pytest.mark.asyncio
async def test_react_core_normal_reply_not_treated_as_mock(monkeypatch, tmp_path):
    """对照: 正常文本回复不受影响 (不中断, 不误判服务不可用)。"""
    monkeypatch.setattr(llm_backend, "get_llm_router",
                        lambda: _FakeRouter(_mock_reply("这是一段正常的最终回答。", is_mock=False)))
    monkeypatch.chdir(tmp_path)

    mw = ReActCoreMiddleware()
    ctx = RunContext("测试任务: 写个说明")
    ctx._pending_messages = [{"role": "system", "content": "系统提示"}]
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    ctx._tool_cache = []

    await mw.on_llm_invoke(ctx)

    assert ctx.interrupted is False, (
        f"正常回复被误判为服务不可用: {ctx.last_error!r}")
    assert ctx.exit_reason != "llm_error"
