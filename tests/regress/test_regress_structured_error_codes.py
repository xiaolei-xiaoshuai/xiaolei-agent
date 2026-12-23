"""回归: 结构化错误判定单源接线 (决策点 D) — 2026-10-08.

守卫四件事:
  1) core/errors.py 冻结契约的词边界语义 ("v1.4290" 不得命中 429);
  2) D1 ErrorClassifier 结构化状态码优先 (429 无模式词 → RATE_LIMIT);
  3) D4 get_error_suggestion 数字键词边界 (版本号不命中, 真 429 仍命中);
  4) D2/D3 接线: tool_executor / llm_backend 不得残留裸子串判定。

红→绿: 修复前 2/3/4 失败 (D1 落 UNKNOWN, D4 误命中, 接线断言残留裸子串)。
"""

from pathlib import Path

from core.errors import (
    has_status_token,
    is_payload_too_long,
    is_rate_limit,
    is_retryable_tool_error,
)
from core.multi_agent_v2.agents.tool_evaluator import (
    ERROR_SUGGESTIONS,
    get_error_suggestion,
)
from core.multi_agent_v2.tools.recovery import ErrorCategory, ErrorClassifier

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_SUGGESTION = "检查输入参数，或换用其他工具"


class _Status429(Exception):
    status_code = 429


class _Status400(Exception):
    status_code = 400


class _Status413(Exception):
    status_code = 413


class _Status418(Exception):
    status_code = 418


class RateLimitError(Exception):
    pass


# ── 1) 契约边沿 (core/errors.py 冻结契约) ──

def test_has_status_token_uses_word_boundary():
    assert has_status_token("v1.4290", 429) is False
    assert has_status_token("error 429", 429) is True


def test_is_rate_limit_structured_precedence():
    assert is_rate_limit(_Status429("quota exhausted")) is True
    # 结构化非 429 → 明确否定, 即便文本含 "rate limit"
    assert is_rate_limit(_Status400("rate limit exceeded"), text="rate limit") is False
    assert is_rate_limit(RateLimitError("boom")) is True


def test_is_payload_too_long_structured_non_413_does_not_veto():
    assert is_payload_too_long(_Status413("too big")) is True
    # openai 上下文超长 = 400 + context_length_exceeded → 不得被结构化 400 否决
    assert is_payload_too_long(_Status400("bad request"), text="context_length_exceeded") is True


def test_is_retryable_tool_error_word_boundary():
    assert is_retryable_tool_error("v1.4290 build") is False
    assert is_retryable_tool_error("timeout") is True


# ── 2) D1: ErrorClassifier 结构化状态码优先 ──

def test_classify_structured_429_without_pattern_words_returns_rate_limit():
    # 消息 "quota exhausted" 不含任何 ERROR_PATTERNS 词 → 修复前落 UNKNOWN
    err = _Status429("quota exhausted")
    assert ErrorClassifier.classify(err) is ErrorCategory.RATE_LIMIT


def test_classify_unmapped_status_code_falls_through_to_patterns():
    # 未映射码 (418) 不否决: 照旧走文本模式循环
    assert ErrorClassifier.classify(_Status418("quota exhausted")) is ErrorCategory.UNKNOWN
    assert ErrorClassifier.classify(_Status418("connection reset")) is ErrorCategory.NETWORK_ERROR


# ── 3) D4: get_error_suggestion 数字键词边界 ──

def test_suggestion_version_number_not_treated_as_status():
    # 修复前: "429" 裸子串命中 "v1.4290" → 返回 429 限流建议
    assert get_error_suggestion("build v1.4290 done") == _DEFAULT_SUGGESTION


def test_suggestion_real_status_token_still_hits():
    assert get_error_suggestion("HTTP error 429") == ERROR_SUGGESTIONS["429"]


# ── 4) D2/D3: 源码接线 (裸子串判定必须归零) ──

def test_llm_backend_no_bare_429_substring_checks():
    src = (_REPO_ROOT / "core" / "engine" / "llm_backend.py").read_text(encoding="utf-8")
    assert '"429" in' not in src
    assert "'429' in" not in src
    assert "is_rate_limit(" in src  # 两处 429 判定接线到 core.errors 单源


def test_tool_executor_no_inline_retryable_keyword_list():
    src = (
        _REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "tool_executor.py"
    ).read_text(encoding="utf-8")
    assert '"timeout", "connection", "network"' not in src
    assert "is_retryable_tool_error(" in src  # 接线到 core.errors 单源
