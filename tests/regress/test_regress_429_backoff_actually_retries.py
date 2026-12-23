"""守卫: 429 退避之后**真的重试**, 而不是睡完就掉 mock (2026-10-20 真机实测根因)。

## 现场 (用户看到的)

```
23:55:52 Agnes 429 限流 (连击=1) →退避 4.6s 后重试
23:55:53 LLM 429 故障转移 DeepSeek失败: 402 (本窗口不再重试)
23:55:57 LLM API 不可用，连续失败=0 backend=Agnes
23:55:57 LLM 第0轮为兜底占位响应 (后端全不可用)
```

Agnes 只 429 了**一次**, 退避 4.6s 之后什么都没发生, 直接判"全后端不可用"。

## 根因

`_chat_impl` / `chat_structured_stream` 的 429 分支是:

```python
if _hb["stalled"]:
    self._note_429_stall(...)
else:
    await _429_sleep(_bk)      # 睡完就走出 except
...
return LLMResponse("[LLM_MOCK] ...")   # 函数尾部
```

**没有 continue / 没有第二次请求**。日志文案 "退避 4.6s 后重试" 是假的。
上层 `_await_llm_recovery` 只能整轮重来 (再撞一次 429), 用户体感 = "执行到一半就失败"。

## 修法

退避结束后在同一请求链里自发重试 (默认 2 次, `XIAOLEI_429_RETRY_MAX` 可调),
重试不再重复领 rate_limiter 令牌 (否则同一段限流等两遍)。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.engine import llm_backend as lb
from core.engine.provider_base import ProviderProfile
from core.engine.provider_registry import register_provider


class _RateStub:
    async def acquire(self, timeout=None, provider=None):
        return True


class _FakeResp:
    usage = None

    class _Choice:
        message = SimpleNamespace(content="ok-from-model", tool_calls=None)

    choices = [_Choice()]


def _profile(monkeypatch):
    monkeypatch.setenv("LRETRY_KEY", "test-key")
    p = ProviderProfile(
        name="lretry", display_name="LRetry",
        env_vars=("LRETRY_KEY",), base_url="https://lretry.example/v1",
        default_model="lretry-model", model_keyword="lretry",
        client_attr="lretry_client", use_flag_attr="_use_lretry",
    )
    register_provider(p)
    return p


def _backend():
    b = lb.GLMBackend.__new__(lb.GLMBackend)          # 跳过 __init__ (不建真 client)
    b.model = "lretry-model"
    b._rate_limiter = _RateStub()
    b._resp_cache = {}
    b._cache_ttl = 300
    b._cache_max_size = 64
    b._consecutive_failures = 0
    b._max_consecutive_failures = 10
    b._rate_429_streak = 0
    b._token_stats = lb.TokenStats()
    return b


def _patch_429(monkeypatch):
    """把 429 路径里所有会"真等/真发"的东西换成桩。"""
    slept = []

    async def _no_sleep(s):
        slept.append(s)

    monkeypatch.setattr(lb, "_429_sleep", _no_sleep)
    monkeypatch.setattr(lb, "_llm_429_failover_threshold", lambda: 99)   # 不故障转移
    monkeypatch.setattr(lb, "log_llm_call", lambda *a, **k: None)
    # 心跳: 假装窗口内有过成功 (排队在走) → 走"照常退避重试"分支
    monkeypatch.setattr(lb._ph.HEARTBEAT, "state",
                        lambda *a, **k: {"stalled": False, "reason": "", "failing_s": 0})
    return slept


@pytest.mark.asyncio
async def test_rate_limit_backoff_really_retries(monkeypatch):
    """第一次 429 → 退避 → 第二次请求必须真的发出去并拿到结果。"""
    _profile(monkeypatch)
    slept = _patch_429(monkeypatch)
    monkeypatch.setattr(lb, "_llm_429_retry_max", lambda: 2)

    calls = []

    async def _create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise Exception("Error code: 429 - rate limit exceeded")
        return _FakeResp()

    b = _backend()
    b.lretry_client = MagicMock()
    b.lretry_client.chat.completions.create = _create

    res = await b._chat_impl([{"role": "user", "content": "hi"}], max_tokens=16)

    assert len(calls) == 2, f"429 之后没有真重试 (只发了 {len(calls)} 次请求)"
    assert res.content == "ok-from-model", f"重试没拿到真实结果: {res.content!r}"
    assert res.is_mock is False
    assert slept, "退避根本没发生"


@pytest.mark.asyncio
async def test_retry_max_zero_keeps_old_behaviour(monkeypatch):
    """`XIAOLEI_429_RETRY_MAX=0` = 老行为 (一次就放弃), 用于紧急回滚。"""
    _profile(monkeypatch)
    _patch_429(monkeypatch)
    monkeypatch.setattr(lb, "_llm_429_retry_max", lambda: 0)

    calls = []

    async def _create(**kwargs):
        calls.append(kwargs)
        raise Exception("Error code: 429 - rate limit exceeded")

    b = _backend()
    b.lretry_client = MagicMock()
    b.lretry_client.chat.completions.create = _create

    res = await b._chat_impl([{"role": "user", "content": "hi"}], max_tokens=16)

    assert len(calls) == 1, "关了重试还发第二次 = 开关没生效"
    assert res.is_mock is True


@pytest.mark.asyncio
async def test_retry_budget_is_capped(monkeypatch):
    """一直 429 → 只重试到上限, 不能无限打 (防烧配额/防卡死)。"""
    _profile(monkeypatch)
    _patch_429(monkeypatch)
    monkeypatch.setattr(lb, "_llm_429_retry_max", lambda: 2)

    calls = []

    async def _create(**kwargs):
        calls.append(kwargs)
        raise Exception("Error code: 429 - too many requests")

    b = _backend()
    b.lretry_client = MagicMock()
    b.lretry_client.chat.completions.create = _create

    res = await b._chat_impl([{"role": "user", "content": "hi"}], max_tokens=16)

    assert len(calls) == 3, f"首次 + 2 次重试 = 3, 实际 {len(calls)}"
    assert res.is_mock is True


@pytest.mark.asyncio
async def test_retry_does_not_double_take_rate_token(monkeypatch):
    """重试不该重新领令牌 —— 同一段限流窗口会被等两遍。"""
    _profile(monkeypatch)
    _patch_429(monkeypatch)
    monkeypatch.setattr(lb, "_llm_429_retry_max", lambda: 2)

    acquires = []

    class _SpyLimiter:
        async def acquire(self, timeout=None, provider=None):
            acquires.append(provider)
            return True

    calls = []

    async def _create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise Exception("Error code: 429 - rate limit exceeded")
        return _FakeResp()

    b = _backend()
    b._rate_limiter = _SpyLimiter()
    b.lretry_client = MagicMock()
    b.lretry_client.chat.completions.create = _create

    await b._chat_impl([{"role": "user", "content": "hi"}], max_tokens=16)

    assert len(calls) == 2
    assert len(acquires) == 1, f"重试又领了一次令牌: {acquires}"


@pytest.mark.asyncio
async def test_stream_path_retries_too(monkeypatch):
    """流式路径同样的坑必须一起修 (旧实现睡完直接 `[LLM_MOCK] 流式调用失败`)。"""
    prof = _profile(monkeypatch)
    slept = _patch_429(monkeypatch)
    monkeypatch.setattr(lb, "_llm_429_retry_max", lambda: 2)

    class _Chunk:
        usage = None

        def __init__(self, text):
            self.choices = [SimpleNamespace(
                delta=SimpleNamespace(content=text, reasoning_content=None,
                                      tool_calls=None),
                finish_reason=None,
            )]

    class _Stream:
        def __aiter__(self):
            async def _gen():
                yield _Chunk("hel")
                yield _Chunk("lo")
            return _gen()

    creates = []

    async def _create(**kwargs):
        creates.append(kwargs)
        if len(creates) == 1:
            raise Exception("Error code: 429 - rate limit exceeded")
        return _Stream()

    client = MagicMock()
    client.chat.completions.create = _create

    b = _backend()
    monkeypatch.setattr(lb.GLMBackend, "_resolve_stream_client",
                        lambda self, target: (client, "lretry-model", prof, False))

    res = await b.chat_structured_stream(
        [{"role": "user", "content": "hi"}], max_tokens=16)

    assert len(creates) == 2, f"流式 429 后没有真重试 (只发了 {len(creates)} 次)"
    assert res.content == "hello", f"流式重试没拿到结果: {res.content!r}"
    assert res.is_mock is False
    assert slept, "流式退避根本没发生"


@pytest.mark.asyncio
async def test_long_backoff_does_not_retry_inline(monkeypatch):
    """退避已经 40 秒还"链内重试"= 让人干等一整分钟, 这时交给上层更划算。

    429 连击会把退避越拉越长 (4.6 → 9.2 → 18 → 43 → 73s)。超 20s 就不再
    链内重试, 也**不白睡** —— 直接返回让 `_await_llm_recovery` 去重试/换模型。
    """
    _profile(monkeypatch)
    slept = _patch_429(monkeypatch)
    monkeypatch.setattr(lb, "_llm_429_retry_max", lambda: 2)
    monkeypatch.setattr(lb, "_llm_429_retry_max_backoff", lambda: 20.0)
    monkeypatch.setattr(lb, "_429_backoff_seconds", lambda e, n: 43.0)

    calls = []

    async def _create(**kwargs):
        calls.append(kwargs)
        raise Exception("Error code: 429 - rate limit exceeded")

    b = _backend()
    b.lretry_client = MagicMock()
    b.lretry_client.chat.completions.create = _create

    res = await b._chat_impl([{"role": "user", "content": "hi"}], max_tokens=16)

    assert len(calls) == 1, f"退避 43s 还链内重试 = 干等: {len(calls)} 次"
    assert slept == [], f"放弃时不白睡, 实际睡了 {slept}"
    assert res.is_mock is True
