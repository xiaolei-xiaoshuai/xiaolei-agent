"""回归守卫: LLM 调用失败分类单源 (对标 OpenCode provider-error.ts isContextOverflow + AIError.isRetryable)

现场:
  1) "该不该重试" 散在 llm_backend 各处, 无单一入口 — 429/5xx/超时/断网该重试,
     上下文超长该压缩, 欠费该 fail-fast, 三件事没有统一答案;
  2) 上下文超长措辞表太薄 (旧 is_payload_too_long 只认 5 个英文词),
     中文现场 (Agnes "Prompt 超长") 全漏 → 白白重试同一份大请求;
  3) 429 正文里的 "too many tokens" 是限流不是溢出 (Cerebras/Bedrock 现场),
     不加排除项会把限流误判成溢出。

语义 (与 OpenCode 对齐):
  - 分类优先级: 限流 > 额度(402) > 上下文溢出 > unknown;
  - is_retryable: rate_limit/unknown → True; context_overflow/quota → False;
  - 429 永不判溢出 (结构化短路在措辞表之前);
  - 未知失败默认可重试 (OpenCode: "transient failures arrive in shapes no
    classifier anticipates")。
"""
from __future__ import annotations

import pytest

from core import errors as E


class _HTTP(Exception):
    """带 status_code 的假异常 — 走 status_code_of 结构化提取"""
    def __init__(self, msg: str, code: int):
        super().__init__(msg)
        self.status_code = code


class _RateLimit(Exception):
    """类型名含 RateLimit — 走 is_rate_limit 的类型名回退路径"""
    pass


@pytest.mark.parametrize("msg,code", [
    ("429 Too Many Requests", 429),
    ("rate limit exceeded", None),
    ("too many requests", None),
])
def test_rate_limit_classified(msg, code):
    exc = _HTTP(msg, code) if code is not None else None
    assert E.classify_llm_error(exc, msg) == "rate_limit"
    assert E.is_retryable(exc, msg) is True


def test_rate_limit_type_name_fallback():
    assert E.classify_llm_error(_RateLimit("rate limit")) == "rate_limit"
    assert E.is_retryable(_RateLimit()) is True


@pytest.mark.parametrize("msg,code", [
    ("insufficient_quota", 402),
    ("insufficient balance, top up required", None),
    ("billing_error", 402),
])
def test_quota_exceeded_not_retryable(msg, code):
    exc = _HTTP(msg, code) if code is not None else None
    assert E.classify_llm_error(exc, msg) == "quota_exceeded"
    assert E.is_retryable(exc, msg) is False


@pytest.mark.parametrize("text", [
    "context_length_exceeded",
    "model_context_window_exceeded",
    "Prompt 超长",
    "上下文超限, 请压缩对话",
    "prompt is too long",
    "maximum context length is 128000 tokens",
    "exceeds the context window",
    "input token count exceeds the maximum",
    "context length is only 8192 tokens",
    "request_too_large",
    "token limit exceeded",
])
def test_context_overflow_phrases(text):
    assert E.is_context_overflow(None, text) is True
    assert E.classify_llm_error(None, text) == "context_overflow"
    assert E.is_retryable(None, text) is False


def test_context_overflow_400_structured_does_not_veto():
    """openai 上下文超长是 400 + context_length_exceeded — 结构化 400 不否决措辞表"""
    exc = _HTTP("context_length_exceeded", 400)
    assert E.is_context_overflow(exc) is True
    assert E.classify_llm_error(exc) == "context_overflow"


def test_429_never_classified_as_overflow():
    """429 正文撞溢出措辞 (Cerebras 'too many tokens') → 限流优先, 不判溢出"""
    exc = _HTTP("429 too many tokens processed per day", 429)
    assert E.is_context_overflow(exc) is False
    assert E.classify_llm_error(exc) == "rate_limit"
    assert E.is_retryable(exc) is True


def test_429_throttle_phrases_excluded_from_overflow():
    """排除项: 限流措辞命中时即使撞 'too many tokens' 也不判溢出"""
    for text in ("too many tokens, please wait", "429 rate limit", "限流"):
        assert E.is_context_overflow(None, text) is False, text


def test_output_limit_phrase_not_overflow():
    """'max_tokens must be less than' 是输出上限不是上下文 — 排除项拦截"""
    assert E.is_context_overflow(None, "max_tokens must be less than 64000") is False
    assert E.is_retryable(None, "max_tokens must be less than 64000") is True  # unknown → 可重试


@pytest.mark.parametrize("text", [
    "连接被重置",
    "connection reset by peer",
    "network timeout",
    "unknown error from provider",
])
def test_unknown_failure_is_retryable(text):
    """OpenCode 语义: 认不出的失败默认可重试 (瞬态故障千奇百怪, 确定性拒绝长得很规矩)"""
    assert E.classify_llm_error(None, text) == "unknown"
    assert E.is_retryable(None, text) is True


def test_5xx_is_unknown_retryable():
    """5xx 不在 429/402/溢出 分类里 → unknown → 可重试 (与旧 _RETRYABLE_CODE_TOKENS 502/503 一致)"""
    exc = _HTTP("internal server error", 500)
    assert E.classify_llm_error(exc) == "unknown"
    assert E.is_retryable(exc) is True
