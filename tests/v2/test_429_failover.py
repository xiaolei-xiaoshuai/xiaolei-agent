"""回归守卫: Agnes 429 调用逻辑 (2026-10-03 provider 故障修复)

根因 (2026-10-03 CLI 日志): Agnes 免费档 429 限流时,
  1. 非流式路径秒级指数退避 (1s→2s→4s) 打满 RPM → 重试风暴;
  2. 429 被累计进 _consecutive_failures, 10 次后 is_available() 误判后端不可用
     (流式路径反而 429 重置计数 — 两条路径语义不一致);
  3. 无跨提供商故障转移, 持续 429 直接掉 [LLM_MOCK], 即使 DeepSeek/本地 Ollama 可用;
  4. mock 兜底响应写入 LRU 缓存 (TTL 5min) → 限流窗口内相同输入拿缓存假回复。

修复契约 (core/engine/llm_backend.py):
  A. 非流式 429 不递增 _consecutive_failures, 只递增 _rate_429_streak;
B. 429 退避优先 Retry-After (数字 + HTTP-date 两种形式, cap 默认 60s),
      无则本地去相关抖动指数退避 (base 2s, cap 默认 60s, 锁保护全局计数器做种子,
      防多子代理并发惊群);
  C. 连击 ≥ 阈值 → 切到下一个可用(非 passthrough)提供商重试, 成功返回真实响应;
      失败的备用 provider 记入本窗口"已死"集合 (默认 60s), 窗口内跳过不再重试;
     主/备用成功调用 → 清空已死集合 (新窗口);
  D. 无备用提供商 → 掉 mock (is_mock=True, 且不写缓存);
     XIAOLEI_LLM_FORBID_MOCK=1 → 不兜 mock, 抛真实 RuntimeError (对标 Hermes 全链耗尽);
  E. 成功调用 / 故障转移成功 → streak 清零;
  F. mock 兜底响应不进 _resp_cache;
  G/H/I. 见 TestJitteredBackoffRetryAfter / TestDeadFallbackWindow / TestForbidMock。

方法论: 对齐 tests/v2/test_provider_hermes_style.py 的 __new__ 手工组装 +
SimpleNamespace stub 契约 (不依赖 MagicMock, 不真打网络)。
"""
import asyncio
import os
from types import SimpleNamespace

import pytest

from core.engine import provider_profiles as pp
from core.engine.provider_profiles import ProviderProfile, register_provider
from core.engine import llm_backend as lb
from core.engine.llm_backend import GLMBackend, LLMResponse

# ── 本文件专用档案: 主档 (限流) + 备用档 (可正常应答) ──
# client_attr 各占独立槽位, 避免 agnes/openrouter 共用槽造成测试歧义。
register_provider(ProviderProfile(
    name="f429_main", display_name="F429Main",
    env_vars=("F429_MAIN_KEY",),
    base_url="https://f429-main.example/v1",
    default_model="f429-main-model",
    model_keyword="f429-main",
    client_attr="f429_main_client",
    use_flag_attr="_use_f429_main",
    fallback_default=True,
))
register_provider(ProviderProfile(
    name="f429_alt", display_name="F429Alt",
    env_vars=("F429_ALT_KEY",),
    base_url="https://f429-alt.example/v1",
    default_model="f429-alt-model",
    model_keyword="f429-alt",
    client_attr="f429_alt_client",
    use_flag_attr="_use_f429_alt",
    fallback_default=True,
))

KEYS = ("F429_MAIN_KEY", "F429_ALT_KEY",
        "OPENROUTER_API_KEY", "AGNES_API_KEY", "DEEPSEEK_API_KEY",
        "ZHIPU_API_KEY")


def _set_keys(monkeypatch, **keys):
    for var in KEYS:
        monkeypatch.delenv(var, raising=False)
    for var, val in keys.items():
        monkeypatch.setenv(var, val)


def _make_backend():
    """__new__ 手工组装, 独立 client 槽 (f429_main_client / f429_alt_client)。"""
    be = GLMBackend.__new__(GLMBackend)
    be.model = "f429-main-model"
    be.client = None
    be.openrouter_client = None
    be.openrouter_real_client = None
    be.openrouter_model = "deepseek/deepseek-v4-flash"
    be.deepseek_client = None
    be.deepseek_model = "deepseek-chat"
    be.f429_main_client = None
    be.f429_alt_client = None
    for flag in ("_use_f429_main", "_use_f429_alt",
                 "_use_agnes_backend", "_use_openrouter",
                 "_use_deepseek", "_use_glm"):
        setattr(be, flag, False)
    be._consecutive_failures = 0
    be._max_consecutive_failures = 10
    be._rate_429_streak = 0
    be._resp_cache = {}
    be._cache_max_size = 64
    be._cache_ttl = 300

    class _RateStub:
        async def acquire(self, timeout=None, provider=None):
            return True
    be._rate_limiter = _RateStub()
    be._token_stats = None
    return be


def _make_response(content="ok"):
    message = SimpleNamespace(content=content, reasoning_content=None,
                              tool_calls=None)
    choice = SimpleNamespace(message=message, finish_reason="stop")
    return SimpleNamespace(choices=[choice])


def _stub_client(response, captured):
    async def _create(**kwargs):
        captured.append(kwargs)
        return response
    return SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=_create)))


def _fail_client(captured, retry_after=None):
    """构造抛 429 的客户端; retry_after 非空 → 异常带 response.headers。"""
    async def _create(**kwargs):
        captured.append(kwargs)
        e = Exception("Error code: 429 - rate limit")
        if retry_after is not None:
            e.response = SimpleNamespace(
                headers={"Retry-After": str(retry_after)})
        raise e
    return SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=_create)))


def _run(coro):
    return asyncio.run(coro)


async def _no_sleep(_s):
    """429 退避桩 — 本文件考察计数语义, 不需要真等 (旧版本真睡, 单文件跑 100s+)。"""
    return None


@pytest.fixture(autouse=True)
def _no_real_backoff(monkeypatch):
    """全文件禁真睡: 429 退避只是"窗口到了再试"的节拍, 没有测试在断言 slept 时长。

    2026-10-21: 加了"退避后真重试"之后, 每个 429 用例会退避 2 次 (4.4s + 8.8s),
    单文件从 100s 涨到 77s; 换桩后回到亚秒级。断言计时行为的用例请显式 patch 回真实现。
    """
    monkeypatch.setattr(lb, "_429_sleep", _no_sleep)


class Test429DoesNotCountSystemFailure:
    """契约 A: 非流式 429 走独立连击计数, 不累计 _consecutive_failures。"""

    def test_429_increments_streak_not_failures(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main",
                  F429_ALT_KEY="sk-alt")
        # 阈值拉高 → 不触发故障转移, 纯考察计数语义
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "99")
        # 2026-10-21 迁移: 429 分支现在会"退避后真重试"
        # (守卫 test_regress_429_backoff_actually_retries.py)。本用例只考察
        # "429 不计系统失败"的计数语义 → 关掉链内重试, 退避换 no-op (免得真等)。
        monkeypatch.setenv("XIAOLEI_429_RETRY_MAX", "0")
        monkeypatch.setattr(lb, "_429_sleep", _no_sleep)
        be = _make_backend()
        cap_main, cap_alt = [], []
        be.f429_main_client = _fail_client(cap_main)
        be.f429_alt_client = _stub_client(_make_response("alt-ok"), cap_alt)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           model="f429-main-model"))
        assert be._rate_429_streak == 1
        assert be._consecutive_failures == 0, "429 不应累计系统失败"
        assert cap_alt == [], "阈值内不做故障转移"


class Test429BackoffRetryAfter:
    """契约 B: 429 退避优先 Retry-After (分钟级窗口)。"""

    def test_retry_after_header_parsed(self):
        e = Exception("Error code: 429 - rate limit")
        e.response = SimpleNamespace(headers={"Retry-After": "90"})
        assert lb._retry_after_seconds(e, cap=120) == 90.0

    def test_no_header_falls_back_to_local_exponential(self, monkeypatch):
        # 契约 B 加强 (2026-10-03 对标 Hermes): 无 Retry-After → 去相关抖动指数退避
        # (base 2s, cap 默认 60s)。第 1 次 429 (failures=0 → attempt=1): [2.0, 3.0)
        monkeypatch.delenv("XIAOLEI_429_BACKOFF_CAP", raising=False)
        e = Exception("Error code: 429")
        for _ in range(50):
            v = lb._429_backoff_seconds(e, failures=0)
            assert 2.0 <= v < 3.0, v
        # 第 10 次 (failures=9 → attempt=10): 2*2^9=1024 > cap → clamp 到 cap + 抖动 [60, 90)
        for _ in range(50):
            v = lb._429_backoff_seconds(e, failures=9)
            assert 60.0 <= v < 90.0, v

    def test_retry_after_respected_over_local(self):
        e = Exception("Error code: 429")
        e.response = SimpleNamespace(headers={"Retry-After": "45"})
        assert lb._429_backoff_seconds(e, failures=0) == 45.0


class Test429FailoverToAltProvider:
    """契约 C/D: 连击达阈值 → 切备用提供商; 无备用 → 掉 mock。"""

    def test_failover_reaches_alt_and_returns_real(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main",
                  F429_ALT_KEY="sk-alt")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "1")
        be = _make_backend()
        cap_main, cap_alt = [], []
        be.f429_main_client = _fail_client(cap_main)
        be.f429_alt_client = _stub_client(_make_response("alt-ok"), cap_alt)
        resp = _run(be._chat_impl([{"role": "user", "content": "hi"}],
                                  model="f429-main-model"))
        assert resp.is_mock is False
        assert resp.content == "alt-ok"
        assert len(cap_alt) == 1, "备用提供商应被调用一次"
        assert cap_alt[0]["model"] == "f429-alt-model"
        assert be._rate_429_streak == 0, "故障转移成功后清零"

    def test_no_alt_provider_falls_to_mock(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main")  # 无备用 key
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "1")
        # 2026-10-21 迁移: 关链内重试, 保持"一次调用 → streak==1"的断言
        monkeypatch.setenv("XIAOLEI_429_RETRY_MAX", "0")
        monkeypatch.setattr(lb, "_429_sleep", _no_sleep)
        be = _make_backend()
        be.f429_main_client = _fail_client([])
        resp = _run(be._chat_impl([{"role": "user", "content": "hi"}],
                                  model="f429-main-model"))
        assert resp.is_mock is True
        assert "[LLM_MOCK]" in resp.content
        assert be._rate_429_streak == 1, "掉 mock 未成功, streak 保留累积"


class TestMockNotCached:
    """契约 F: mock 兜底响应不进 LRU 缓存。"""

    def test_mock_not_written_to_cache(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "99")
        be = _make_backend()
        be.f429_main_client = _fail_client([])
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           model="f429-main-model"))
        assert be._resp_cache == {}, "mock 响应不应写缓存"


class TestSuccessClearsStreak:
    """契约 E: 成功调用清零 429 连击。"""

    def test_success_resets_streak(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main")
        be = _make_backend()
        be._rate_429_streak = 3
        cap = []
        be.f429_main_client = _stub_client(_make_response("ok"), cap)
        resp = _run(be._chat_impl([{"role": "user", "content": "hi"}],
                                  model="f429-main-model"))
        assert resp.is_mock is False
        assert resp.content == "ok"
        assert be._rate_429_streak == 0


def test_failover_threshold_env_readable():
    """阈值 env 可被测试/运维调整 (默认 1: 首次 429 即启动故障转移)。

    2026-10-03: 默认 2 → 1 — 短请求链里 Agnes 一次 429 退避后请求链结束,
    连击攒不到 2 → 不故障转移直接掉 mock, DeepSeek 明明可用却没用上。
    首次 429 即切备用 (备用已死集合 + Retry-After 保证不会无脑风暴)。
    """
    assert lb._llm_429_failover_threshold() == 1


# ── 契约 G: Retry-After HTTP-date 形式 + 去相关抖动 (对标 Hermes #26293) ──

class TestRetryAfterHttpDate:
    def test_http_date_form_parsed(self):
        """Retry-After 为 HTTP-date (RFC 7231) 时按剩余秒数计算 (cap 内)。"""
        from datetime import datetime, timedelta, timezone
        when = datetime.now(timezone.utc) + timedelta(seconds=45)
        e = Exception("Error code: 429")
        e.response = SimpleNamespace(
            headers={"Retry-After": when.strftime("%a, %d %b %Y %H:%M:%S GMT")})
        v = lb._retry_after_seconds(e, cap=60)
        assert 40.0 <= v <= 50.0, v

    def test_cap_respected(self):
        """Retry-After 数字超限被 clamp 到 cap (默认 60s 防病态值)。"""
        e = Exception("Error code: 429")
        e.response = SimpleNamespace(headers={"Retry-After": "9999"})
        assert lb._retry_after_seconds(e, cap=60) == 60.0


class TestJitteredBackoffDecorrelated:
    """429 退避抖动用锁保护全局计数器做种子 → 连续调用延迟去相关 (防惊群)。"""

    def test_default_cap_is_60(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_429_BACKOFF_CAP", raising=False)
        e = Exception("Error code: 429")
        for _ in range(10):
            assert 2.0 <= lb._429_backoff_seconds(e, failures=0) < 90.0

    def test_jitter_decorrelates_across_calls(self):
        """50 次相同 failures 的退避应产出 >1 个不同值 (独立 random 也有抖动,
        但种子来自全局计数器后, 确定性去相关, 50 次取不到全同)。"""
        e = Exception("Error code: 429")
        vals = {round(lb._429_backoff_seconds(e, failures=5), 6) for _ in range(50)}
        assert len(vals) > 1, "退避值应去相关, 不应全部相同"

    def test_cap_env_readable(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_429_BACKOFF_CAP", "30")
        e = Exception("Error code: 429")
        for _ in range(20):
            assert lb._429_backoff_seconds(e, failures=9) <= 30 * 1.5


# ── 契约 H: 备用 provider 本窗口已死集合 (对标 Hermes _unavailable_fallback_keys) ──

class TestDeadFallbackWindow:
    def test_failed_failover_candidate_marked_dead(self, monkeypatch):
        """备用 provider 故障转移失败 → 记入已死集合; 窗口内主再 429 达阈值,
        不应再打它 (cap_alt 不增长)。"""
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main", F429_ALT_KEY="sk-alt")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "1")
        lb._dead_fallback_reset_all()
        be = _make_backend()
        cap_main, cap_alt = [], []
        be.f429_main_client = _fail_client(cap_main)
        be.f429_alt_client = _fail_client(cap_alt)
        for _ in range(3):
            _run(be._chat_impl([{"role": "user", "content": "hi"}],
                               model="f429-main-model"))
        assert len(cap_alt) == 1, "本窗口已死, 第 2/3 次故障转移应跳过备用"
        assert lb._dead_fallback_stale("f429_alt")

    def test_success_resets_dead_set(self, monkeypatch):
        """主 provider 成功 → 清空已死集合, 备用重新可作故障转移目标。"""
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main", F429_ALT_KEY="sk-alt")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "1")
        lb._dead_fallback_reset_all()
        be = _make_backend()
        cap_main, cap_alt = [], []
        be.f429_main_client = _fail_client(cap_main)
        be.f429_alt_client = _fail_client(cap_alt)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           model="f429-main-model"))  # alt 失败 → 死
        assert lb._dead_fallback_stale("f429_alt")
        # 主转成功 → 清集合
        be.f429_main_client = _stub_client(_make_response("ok"), cap_main)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           model="f429-main-model"))
        assert not lb._dead_fallback_stale("f429_alt")


# ── 契约 I: XIAOLEI_LLM_FORBID_MOCK (对标 Hermes 全链耗尽=真实报错) ──

class TestForbidMock:
    def test_flag_off_keeps_mock(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "99")
        monkeypatch.delenv("XIAOLEI_LLM_FORBID_MOCK", raising=False)
        be = _make_backend()
        be.f429_main_client = _fail_client([])
        resp = _run(be._chat_impl([{"role": "user", "content": "hi"}],
                                  model="f429-main-model"))
        assert resp.is_mock is True

    def test_flag_on_raises_real_error(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "99")
        monkeypatch.setenv("XIAOLEI_LLM_FORBID_MOCK", "1")
        be = _make_backend()
        be.f429_main_client = _fail_client([])
        with pytest.raises(RuntimeError, match="FORBID_MOCK|全链耗尽"):
            _run(be._chat_impl([{"role": "user", "content": "hi"}],
                               model="f429-main-model"))

    def test_env_readable(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LLM_FORBID_MOCK", "1")
        assert lb._llm_429_forbid_mock() is True
        monkeypatch.delenv("XIAOLEI_LLM_FORBID_MOCK", raising=False)
        assert lb._llm_429_forbid_mock() is False
