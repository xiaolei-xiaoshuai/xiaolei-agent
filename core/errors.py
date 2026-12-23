"""结构化错误判定单源 — 决策点 D 修复 (2026-10-08)。

语义原则:
  1) 结构化命中即 True — 异常带明确状态码/类型 → 直接采信;
  2) 结构化明确否定才否决 — 只有拿到"确实是别的状态码"才推翻子串判断;
  3) 拿不到结构化信息 → 回退文本子串, 与旧五处裸子串匹配只增不减。

唯一例外: is_payload_too_long 的结构化非 413 不否决 — openai 上下文超长返回
400 + context_length_exceeded, 见该函数 docstring。

替代散落的 `"429" in err` / `"413" in err` 裸子串 (根因: "v1.4290" 内含子串
"429" 误命中类事故; 词边界判定防误报)。
"""

from __future__ import annotations

import re
from typing import Any, Optional

_MAX_CAUSE_DEPTH = 3

# 旧 tool_executor 可重试子串 — 词 token 逐字保留; 数字码走词边界
# ("429" 裸子串会把 "v1.4290" 误判可重试 — 与 D 项根因同类, 数字码统一
#  has_status_token, 词 token 无此问题保持 in 判定)
_RETRYABLE_WORD_TOKENS = ("timeout", "connection", "network")
_RETRYABLE_CODE_TOKENS = (503, 502, 429)

_TOKEN_RE_CACHE: dict = {}


def _as_int(v: Any) -> Optional[int]:
    """宽松整数化 (bool 拒绝; '429' 字符串接受)。非状态码语义 → None。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def status_code_of(exc: Any) -> Optional[int]:
    """从异常链提取 HTTP 状态码。

    检查顺序: status_code → http_status → response.status_code,
    沿 __cause__ 限深 3 层。取不到 → None (调用方走文本回退)。
    """
    cur = exc
    for _ in range(_MAX_CAUSE_DEPTH):
        if cur is None:
            return None
        for attr in ("status_code", "http_status"):
            v = _as_int(getattr(cur, attr, None))
            if v is not None:
                return v
        resp = getattr(cur, "response", None)
        if resp is not None:
            v = _as_int(getattr(resp, "status_code", None))
            if v is not None:
                return v
        cur = getattr(cur, "__cause__", None)
    return None


def has_status_token(text: Any, code: int) -> bool:
    """text 中存在独立状态码 token (前后非数字) — 防 'v1.4290' 子串 '429' 误命中。"""
    if not isinstance(text, str) or not text:
        return False
    pat = _TOKEN_RE_CACHE.get(code)
    if pat is None:
        pat = re.compile(rf"(?<!\d){int(code)}(?!\d)")
        _TOKEN_RE_CACHE[code] = pat
    return pat.search(text) is not None


def is_rate_limit(exc: Any = None, text: Optional[str] = None) -> bool:
    """限流判定。

    结构化: 429 → True; 拿到码但不是 429 → False (明确否定);
    无码但类型名含 RateLimit → True; 无结构化 → 文本回退。
    """
    code = status_code_of(exc)
    if code is not None:
        return code == 429
    if exc is not None and "ratelimit" in type(exc).__name__.lower():
        return True
    src = text if isinstance(text, str) else ("" if exc is None else str(exc))
    if not src:
        return False
    low = src.lower()
    return (
        has_status_token(src, 429)
        or "rate limit" in low
        or "too many requests" in low
    )


def is_payload_too_long(exc: Any = None, text: Optional[str] = None) -> bool:
    """prompt/载荷超长判定 — 413 位点单源。

    413 → True; 其余一律文本回退: 结构化非 413 **不否决** (openai 上下文超长
    返回 400 + context_length_exceeded, 否决会漏判)。文本 token 在旧三词
    (prompt_too_long / too long / 413) 基础上只增 context_length_exceeded
    与 maximum context length。
    """
    if status_code_of(exc) == 413:
        return True
    src = text if isinstance(text, str) else ("" if exc is None else str(exc))
    if not src:
        return False
    low = src.lower()
    return (
        has_status_token(src, 413)
        or "prompt_too_long" in low
        or "too long" in low
        or "context_length_exceeded" in low
        or "maximum context length" in low
    )


def is_retryable_tool_error(text: Any, status: Optional[int] = None) -> bool:
    """工具错误可重试判定 — 旧 6 子串逐字保留 + 可选结构化短路。

    status 给定: 429/502/503 → True; 其余 4xx (408/425 除外) → False;
    未覆盖码 → 文本回退。status=None → 纯文本 (与旧 tool_executor 行为一致)。
    """
    if status is not None:
        if status in (429, 502, 503):
            return True
        if 400 <= status < 500 and status not in (408, 425):
            return False
    src = text if isinstance(text, str) else "" if text is None else str(text)
    if any(kw in src for kw in _RETRYABLE_WORD_TOKENS):
        return True
    return any(has_status_token(src, code) for code in _RETRYABLE_CODE_TOKENS)


# 不可恢复错误: 欠费/配额/身份类硬错 → 单次 fail-fast, 立即切备用, 不累计 _consecutive_failures
_UNRECOVERABLE_CODE_TOKENS = (402,)
_UNRECOVERABLE_WORD_TOKENS = (
    "insufficient", "billing", "account closed", "account has been closed",
    "payment method", "credit card", "subscription", "plan limit",
    "quota exceeded", "usage capped",
)


# 上下文溢出措辞表 — 对标 OpenCode packages/ai/src/provider-error.ts 的
# isContextOverflow (40+ 条跨厂商措辞 + 排除项), 小雷版侧只增不减:
#  ① 中文措辞 (Agnes 思考模型 / Z.ai "Prompt 超长" 类现场);
#  ② openai 原生 code context_length_exceeded / model_context_window_exceeded
#     (OpenCode patterns 已有, 收进本表使其成为位点单源);
#  ③ exclusions: 429 正文的 "too many tokens" 是限流不是溢出 (Cerebras
#     token_quota / Bedrock "Too many tokens, please wait"), "max_tokens
#     must be less than" 是输出上限不是上下文 — 命中排除项一律不判溢出。
_CONTEXT_OVERFLOW_PATTERNS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"prompt is too long",
        r"input is too long for (?:the )?(?:requested|selected) model",
        r"too large for the model'?s configured input limit",
        r"exceeded this model context window limit",
        r"exceeds the context window",
        r"exceeds (?:the )?(?:model'?s )?maximum context length",
        r"input token count.*exceeds the maximum",
        r"number of input tokens exceeds maximum length",
        r"tokens in request more than max tokens allowed",
        r"maximum prompt length is \d+",
        r"reduce the length of the messages",
        r"requested input length \d+ exceeds maximum input length",
        r"maximum context length is \d+ tokens",
        r"exceeds (?:the )?maximum allowed input length of [\d,]+ tokens?",
        r"input(?: \(\d+ tokens\))? is longer than the model'?s context length",
        r"exceeds the limit of \d+",
        r"exceeds the available context size",
        r"greater than the context length",
        r"inputs`? ?tokens ?\+ ?max_new_tokens ?must be <= \d+",
        r"context window exceeds limit",
        r"context window exceeded",
        r"exceeded model token limit",
        r"context[_ ]length[_ ]exceeded",
        r"context length is only \d+ tokens",
        r"input length.*exceeds.*context length",
        r"prompt (?:too long|exceeds max length|超长)",
        r"too large for model with \d+ maximum context length",
        r"prompt has [\d,]+ tokens?,? ?(?:but)? the configured context size is [\d,]+ tokens?",
        r"model_context_window_exceeded",
        r"range of input length should be",
        r"token limit exceeded",
        r"request_too_large",
        r"context_length_exceeded",
        r"maximum context length",
        # 中文措辞: 裸「超长」是 Agnes 思考模型 / Z.ai 常见现场 (如 "Prompt 超长"),
        # 但「超长」也出现在 "输入超长" "对话超长" 等, 一并收; 限流类措辞已由排除项拦截。
        r"超长",
        r"上下文超",
        r"超出.*?上下文",
        r"上下文.*?(超出|超长|超限|过大)",
    )
)
# 排除项 (命中即"不是溢出"): 限流类措辞在 429 场景下会与溢出措辞撞车,
# 必须先排除。OpenCode exclusions + 中文对应。
_CONTEXT_OVERFLOW_EXCLUSIONS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"^(throttling error|service unavailable):",
        r"rate limit",
        r"too many requests",
        r"max[_ ]tokens must be less than",
        r"too many tokens(?: per day)?, ?please wait",
        r"限流",
        r"请求过于频繁",
    )
)


def is_context_overflow(exc: Any = None, text: Optional[str] = None) -> bool:
    """上下文超长判定 — 单源 (对标 OpenCode isContextOverflow)。

    语义: 结构化 413 → True; 429 → 永不判溢出 (限流优先, 正文措辞再像溢出
    也不认 — 对齐 OpenCode "429 bodies are throttles even when their wording
    matches an overflow phrase"); 拿到码且非 429/413 → 文本措辞仍可命中
    (openai 上下文超长是 400 + context_length_exceeded, 结构化不否决)。
    文本回退: 先排除项后措辞表; 认不出 → False (调用方按 is_retryable 判)。
    """
    code = status_code_of(exc)
    if code == 413:
        return True
    if code == 429:
        return False
    src = text if isinstance(text, str) else ("" if exc is None else str(exc))
    if not src:
        return False
    if any(p.search(src) for p in _CONTEXT_OVERFLOW_EXCLUSIONS):
        return False
    return any(p.search(src) for p in _CONTEXT_OVERFLOW_PATTERNS)


# 可重试判定分类 (对标 OpenCode AIError.isRetryable, 单一入口回答
# "这个 LLM 调用失败该不该原样重试"):
#   RateLimit        429 — 退避后重试
#   QuotaExceeded   402 / insufficient / billing — 重试无用 (fail-fast 切备用)
#   ContextOverflow 上下文超长 — 重试无用 (该压缩, 不该重发同一大请求)
#   Timeout / 5xx / 网络抖动 — 重试
#   Unknown         认不出 — 重试 (OpenCode 语义: 分类器只记录确定性证据,
#                     瞬态故障恰恰长成分类器没预料过的样子)
_LLM_ERROR_CLASSIFICATIONS = (
    "rate_limit", "quota_exceeded", "context_overflow", "unknown",
)


def classify_llm_error(exc: Any = None, text: Optional[str] = None) -> str:
    """LLM 调用失败分类单源 — 优先级: 限流 > 额度 > 溢出 > 未知。

    优先级理由: 一个 429 正文可能同时撞"too many tokens"溢出措辞 (Cerebras
    现场), 限流必须优先; QuotaExceeded (402) 与 RateLimit (429) 状态码不
    撞, 顺序不敏感, 放 402 判定在溢出之前是保守选择 — 402 命中即"没钱"。
    """
    code = status_code_of(exc)
    if is_rate_limit(exc, text):
        return "rate_limit"
    if is_unrecoverable_error(exc, text) or code == 402:
        return "quota_exceeded"
    if is_context_overflow(exc, text):
        return "context_overflow"
    return "unknown"


def is_retryable(exc: Any = None, text: Optional[str] = None) -> bool:
    """失败可否原样重试 — 调用方决策"重发 vs 换路 vs 放弃"的单一入口。

    rate_limit / unknown → True; context_overflow → False (压缩, 别重发);
    quota_exceeded → False (切备用, 别在死账号上烧时间)。
    超时类 (TimeoutError 及 timeout/connection/network 文本) 归入 unknown
    → True, 与 OpenCode "transport failures that did not deliver an
    accepted write" 可重试语义一致。
    """
    cls = classify_llm_error(exc, text)
    if cls in ("context_overflow", "quota_exceeded"):
        return False
    return True


def is_unrecoverable_error(exc: Any = None, text: Optional[str] = None) -> bool:
    """不可恢复错误判定 — 402 / insufficient / billing 等硬错。

    结构化: 402 → True; 其余 4xx 不否决 (文本回退);
    无码但类型名含 BillingError / PaymentError → True;
    文本回退: _UNRECOVERABLE_WORD_TOKENS 子串匹配。
    """
    code = status_code_of(exc)
    if code is not None:
        return code == 402
    if exc is not None:
        _tname = type(exc).__name__
        if "billing" in _tname.lower() or "payment" in _tname.lower():
            return True
    src = text if isinstance(text, str) else ("" if exc is None else str(exc))
    if not src:
        return False
    low = src.lower()
    return any(tok in low for tok in _UNRECOVERABLE_WORD_TOKENS)
