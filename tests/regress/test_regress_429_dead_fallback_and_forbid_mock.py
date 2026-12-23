"""回归守卫 (2026-10-03 提供商对标 Hermes 加强):

1. 备用 provider 429 故障转移失败 → 本窗口"已死"集合, 窗口内不再反复打它
   (对标 hermes _unavailable_fallback_keys); 主成功调用 → 清空 (新窗口)。
2. XIAOLEI_LLM_FORBID_MOCK=1 → 全链耗尽抛真实 RuntimeError, 不再掉 mock
   假回复 (对标 hermes 全链耗尽=真实报错); 默认关闭时保留 mock 兜底。

详细契约 (含 G: Retry-After HTTP-date + 去相关抖动) 见 tests/v2/test_429_failover.py。
本文件是 AGENTS.md "修一个 bug 提交 1 个最小回归测试" 约定的对应落点。
"""
import asyncio
from types import SimpleNamespace

import pytest

from core.engine import llm_backend as lb
from core.engine import provider_profiles as pp
from core.engine.provider_profiles import ProviderProfile, register_provider

# 复用 429 故障转移测试的独立档案槽 (避免与真实档案互相串扰)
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
    be = lb.GLMBackend.__new__(lb.GLMBackend)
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


def _fail_client(captured, retry_after=None):
    async def _create(**kwargs):
        captured.append(kwargs)
        e = Exception("Error code: 429 - rate limit")
        if retry_after is not None:
            e.response = SimpleNamespace(
                headers={"Retry-After": str(retry_after)})
        raise e
    return SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=_create)))


def _stub_client(response, captured):
    async def _create(**kwargs):
        captured.append(kwargs)
        return response
    return SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=_create)))


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _fast_429(monkeypatch):
    """2026-10-20 迁移: 429 分支已经会"退避后真重试" (见
    test_regress_429_backoff_actually_retries.py)。本文件只关心"已死备用是否被
    反复撞", 不关心重试次数 —— 关掉链内重试 (`XIAOLEI_429_RETRY_MAX=0`) 保持原
    断言语义; 同时把退避 sleep 换成 no-op (旧版本这里是真睡, 单个用例跑了 5 分钟,
    还把 60s 的死窗口睡过期 → 备用被撞 4 次)。
    """
    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(lb, "_429_sleep", _no_sleep)
    monkeypatch.setenv("XIAOLEI_429_RETRY_MAX", "0")


class TestDeadFallbackWindow:
    """备用 provider 失败 → 本窗口不再重试它。"""

    def test_failed_candidate_not_retried_within_window(self, monkeypatch):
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
        assert len(cap_alt) == 1
        assert lb._dead_fallback_stale("f429_alt")

    def test_main_success_clears_dead_set(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main", F429_ALT_KEY="sk-alt")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "1")
        lb._dead_fallback_reset_all()
        be = _make_backend()
        cap_main, cap_alt = [], []
        be.f429_main_client = _fail_client(cap_main)
        be.f429_alt_client = _fail_client(cap_alt)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           model="f429-main-model"))
        assert lb._dead_fallback_stale("f429_alt")
        be.f429_main_client = _stub_client(_make_response("ok"), cap_main)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           model="f429-main-model"))
        assert not lb._dead_fallback_stale("f429_alt")

    def test_window_env_readable(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_429_DEAD_WINDOW", "42")
        assert lb._llm_429_failover_dead_window() == 42.0
        monkeypatch.delenv("XIAOLEI_429_DEAD_WINDOW", raising=False)
        assert lb._llm_429_failover_dead_window() == 60.0


class TestForbidMock:
    """XIAOLEI_LLM_FORBID_MOCK=1 → 全链耗尽真实报错, 不兜 mock。"""

    def test_flag_on_raises(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "99")
        monkeypatch.setenv("XIAOLEI_LLM_FORBID_MOCK", "1")
        be = _make_backend()
        be.f429_main_client = _fail_client([])
        with pytest.raises(RuntimeError):
            _run(be._chat_impl([{"role": "user", "content": "hi"}],
                               model="f429-main-model"))

    def test_flag_off_keeps_mock(self, monkeypatch):
        _set_keys(monkeypatch, F429_MAIN_KEY="sk-main")
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "99")
        monkeypatch.delenv("XIAOLEI_LLM_FORBID_MOCK", raising=False)
        be = _make_backend()
        be.f429_main_client = _fail_client([])
        resp = _run(be._chat_impl([{"role": "user", "content": "hi"}],
                                  model="f429-main-model"))
        assert resp.is_mock is True
