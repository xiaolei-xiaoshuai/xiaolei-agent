"""用 Hermes 同款测试方法测试小雷版提供商 (ProviderProfile) 处理

方法论逐项对齐 Hermes tests/:
  1. 选择语义固定 (tests/tools/test_strict_provider_selection.py):
     每个测试在"恰好一种 env 配置"下固定"恰好一个路由结果"。
     配置决定路由, 测试宇宙 hermetic (conftest 清凭据, monkeypatch 显式设定)。
  2. 响应 stub + None 守卫 (tests/tools/test_llm_content_none_guard.py):
     用 SimpleNamespace 组装 OpenAI 兼容响应/客户端 (不依赖 MagicMock),
     验证每个 content 消费点对 content=None 安全, reasoning 兜底提取正确。
  3. 网络契约 (Hermes fetch_models 测试): monkeypatch urllib 边界,
     固定 200/403/UA回退/health_check 关闭 的解析行为。
  4. 执行方式: 走 scripts/run_tests.sh 的 hermetic 每文件 subprocess
     (干净 env + 独立 temproot + FLAKY 重试) — Hermes 同款运行器语义。

本文件是新增测试, 不修改任何源码。
"""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.engine import provider_profiles as pp
from core.engine.provider_profiles import (
    OMIT_TEMPERATURE,
    ProviderProfile,
    register_provider,
)
from core.engine.llm_backend import GLMBackend
from core.engine.check_env import check_env


# ── 模块级注册: 本文件专用档案 (独立 key 变量, 不影响内置 4 档案路由) ──
register_provider(ProviderProfile(
    name="hstest_reason", display_name="HSTestReason",
    env_vars=("HSTEST_REASON_KEY",),
    base_url="https://hstest-reason.example/v1",
    default_model="hst-m1",
    model_keyword="hst-reason",
    client_attr="openrouter_client",
    use_flag_attr="_use_hstest_reason",
    reasoning_fallback=True,
    fallback_default=False,
))
register_provider(ProviderProfile(
    name="hstest_plain", display_name="HSTestPlain",
    env_vars=("HSTEST_PLAIN_KEY",),
    base_url="https://hstest-plain.example/v1",
    default_model="hst-m2",
    model_keyword="hst-plain",
    client_attr="openrouter_client",
    use_flag_attr="_use_hstest_plain",
    reasoning_fallback=False,
    fallback_default=False,
))
register_provider(ProviderProfile(
    name="hstest_fixed", display_name="HSTestFixed",
    env_vars=("HSTEST_FIXED_KEY",),
    base_url="https://hstest-fixed.example/v1",
    default_model="hst-m3",
    model_keyword="hst-fixed",
    client_attr="openrouter_client",
    use_flag_attr="_use_hstest_fixed",
    fixed_temperature=0.2,
    fallback_default=False,
))
register_provider(ProviderProfile(
    name="hstest_omit", display_name="HSTestOmit",
    env_vars=("HSTEST_OMIT_KEY",),
    base_url="https://hstest-omit.example/v1",
    default_model="hst-m4",
    model_keyword="hst-omit",
    client_attr="openrouter_client",
    use_flag_attr="_use_hstest_omit",
    fixed_temperature=OMIT_TEMPERATURE,
    fallback_default=False,
))

class _ExtraBodyProfile(ProviderProfile):
    """Hermes 式: 子类覆盖 hook (OpenRouter 怪癖同型)"""
    def build_extra_body(self, *, session_id=None, **context):
        return {"reasoning": {"effort": "low"}}
    def build_api_kwargs_extras(self, *, reasoning_config=None, **context):
        return ({"top_custom": 1}, {"body_custom": 2})

register_provider(_ExtraBodyProfile(
    name="hstest_hook", display_name="HSTestHook",
    env_vars=("HSTEST_HOOK_KEY",),
    base_url="https://hstest-hook.example/v1",
    default_model="hst-m5",
    model_keyword="hst-hook",
    client_attr="openrouter_client",
    use_flag_attr="_use_hstest_hook",
    fallback_default=False,
))

BUILTIN_KEYS = ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY",
                "AGNES_API_KEY", "ZHIPU_API_KEY")


def _set_keys(monkeypatch, **keys):
    """Hermes 同款: 配置由测试显式声明 (conftest 已清凭据, monkeypatch 保证还原)"""
    for var in BUILTIN_KEYS:
        monkeypatch.delenv(var, raising=False)
    for var, val in keys.items():
        monkeypatch.setenv(var, val)


# ── Hermes 响应 stub 工具 (test_llm_content_none_guard._make_response 同款) ──

def _make_response(content, reasoning_content=None, tool_calls=None):
    message = SimpleNamespace(content=content,
                              reasoning_content=reasoning_content,
                              tool_calls=tool_calls)
    choice = SimpleNamespace(message=message, finish_reason="stop")
    return SimpleNamespace(choices=[choice])


def _make_stream(chunks):
    """chunks: [(content, reasoning_content), ...] 逐块 yield (OpenAI 流式形态)"""
    async def _gen():
        for content, reasoning in chunks:
            delta = SimpleNamespace(content=content,
                                    reasoning_content=reasoning,
                                    tool_calls=None)
            yield SimpleNamespace(choices=[
                SimpleNamespace(delta=delta, finish_reason="stop")])
    return _gen()


def _stub_client(response, captured):
    """SimpleNamespace 组装客户端 (Hermes 风格, 不依赖 MagicMock)"""
    async def _create(**kwargs):
        captured.append(kwargs)
        return response
    return SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=_create)))


class _RateStub:
    async def acquire(self, timeout=None, provider=None):
        return True


def _make_backend(model="agnes-3.0-flash"):
    """__new__ 手工组装 (本项目既有测试契约 test_backend_name_property 同型)"""
    be = GLMBackend.__new__(GLMBackend)
    be.model = model
    be.client = None
    be.deepseek_client = None
    be.openrouter_client = None
    be.openrouter_real_client = None
    be.openrouter_model = "deepseek/deepseek-v4-flash"
    be.deepseek_model = "deepseek-chat"
    for flag in ("_use_agnes_backend", "_use_openrouter",
                 "_use_deepseek", "_use_glm"):
        setattr(be, flag, False)
    be._consecutive_failures = 0
    be._max_consecutive_failures = 10
    be._rate_429_streak = 0
    be._resp_cache = {}
    be._cache_max_size = 64
    be._cache_ttl = 300
    be._rate_limiter = _RateStub()
    return be


def _run(coro):
    """同步跑协程 (Hermes 用 get_event_loop().run_until_complete;
    Python 3.14 用等价的 asyncio.run)"""
    return asyncio.run(coro)


# ═══ 1. 选择语义固定 (Hermes test_strict_provider_selection 同款) ═══

class TestRouteSelectionSemantics:
    """每种 env 配置下, 路由结果被逐个固定 (配置决定路由, 无凭据嗅探)"""

    def test_no_keys_routes_none(self, monkeypatch):
        _set_keys(monkeypatch)
        assert pp.route("anything") is None

    def test_agnes_only_owned_model_routes_agnes(self, monkeypatch):
        _set_keys(monkeypatch, AGNES_API_KEY="sk-agnes")
        assert pp.route("agnes-3.0-flash").name == "agnes"

    def test_agnes_only_neutral_model_fallbacks_agnes(self, monkeypatch):
        _set_keys(monkeypatch, AGNES_API_KEY="sk-agnes")
        assert pp.route("gpt-x").name == "agnes"

    def test_deepseek_only_slug_still_reachable(self, monkeypatch):
        """deepseek-only 配置无 passthrough 档案 → slug 落入 keyword 链 (保留旧行为)"""
        _set_keys(monkeypatch, DEEPSEEK_API_KEY="sk-ds")
        assert pp.route("deepseek/deepseek-v4-flash").name == "deepseek"

    def test_deepseek_only_non_ds_model_routes_none(self, monkeypatch):
        _set_keys(monkeypatch, DEEPSEEK_API_KEY="sk-ds")
        assert pp.route("gpt-x") is None  # deepseek fallback_default=False

    def test_dual_key_slug_routes_passthrough(self, monkeypatch):
        """P0 修复固定: OR+DS 双配时 OpenRouter slug 不再被 deepseek keyword 抢占"""
        _set_keys(monkeypatch, OPENROUTER_API_KEY="sk-or", DEEPSEEK_API_KEY="sk-ds")
        assert pp.route("deepseek/deepseek-v4-flash").name == "openrouter"

    def test_dual_key_native_ds_id_still_native(self, monkeypatch):
        """无 '/' 的原生 ID 仍走 keyword → deepseek 原生端点"""
        _set_keys(monkeypatch, OPENROUTER_API_KEY="sk-or", DEEPSEEK_API_KEY="sk-ds")
        assert pp.route("deepseek-chat").name == "deepseek"

    def test_triple_key_agnes_model_goes_agnes(self, monkeypatch):
        """P0 修复固定: 三 key 全配时 agnes 自家模型不再落入 openrouter 兜底"""
        _set_keys(monkeypatch, OPENROUTER_API_KEY="sk-or",
                  AGNES_API_KEY="sk-agnes", DEEPSEEK_API_KEY="sk-ds")
        assert pp.route("agnes-3.0-flash").name == "agnes"

    def test_triple_key_neutral_model_first_fallback(self, monkeypatch):
        _set_keys(monkeypatch, OPENROUTER_API_KEY="sk-or",
                  AGNES_API_KEY="sk-agnes", DEEPSEEK_API_KEY="sk-ds")
        assert pp.route("gpt-5.5").name == "agnes"  # 字母序首个 fallback_default

    def test_glm_only_reachable(self, monkeypatch):
        """P2 修复固定: GLM-only 配置不再整段落 mock"""
        _set_keys(monkeypatch, ZHIPU_API_KEY="sk-glm")
        assert pp.route("glm-4-flash").name == "glm"

    def test_alias_lookup_independent_of_route(self, monkeypatch):
        assert pp.get_profile("bigmodel").name == "glm"
        assert pp.get_profile("openrouter.ai").name == "openrouter"
        assert pp.get_profile("no-such-provider") is None

    def test_registration_order_is_fallback_priority(self):
        # 插件按字母序扫描: agnes < deepseek < glm < openrouter
        assert [p.name for p in pp.list_profiles()][:4] == \
            ["agnes", "deepseek", "glm", "openrouter"]

    def test_re_register_last_writer_wins(self):
        dup1 = register_provider(ProviderProfile(
            name="hstest_dup", aliases=("dup-old",), env_vars=("HST_DUP_KEY",)))
        dup2 = register_provider(ProviderProfile(
            name="hstest_dup", aliases=("dup-new",), env_vars=("HST_DUP_KEY",)))
        assert pp.get_profile("hstest_dup") is dup2
        assert pp.get_profile("dup-old") is None      # 旧别名清除
        assert pp.get_profile("dup-new") is dup2


# ═══ 2. content=None 守卫 + reasoning 兜底 (Hermes None-guard 同款) ═══

class TestContentNoneGuards:
    """OpenAI 兼容 API 在 tool-only / reasoning-only 输出时 content=None,
    每个消费点必须安全 (对齐 test_llm_content_none_guard)"""

    def test_nonstream_none_content_falls_back_reasoning(self, monkeypatch):
        _set_keys(monkeypatch, AGNES_API_KEY="sk-agnes")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(
            _make_response(None, reasoning_content="thinking..."), captured)
        resp = _run(be._chat_impl(
            [{"role": "user", "content": "hi"}], model="agnes-x"))
        assert resp.content == "thinking..."
        assert resp.is_mock is False

    def test_nonstream_none_content_both_empty(self, monkeypatch):
        _set_keys(monkeypatch, AGNES_API_KEY="sk-agnes")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(
            _make_response(None, reasoning_content=None), captured)
        resp = _run(be._chat_impl(
            [{"role": "user", "content": "hi"}], model="agnes-x"))
        assert resp.content == ""

    def test_nonstream_none_content_no_fallback_profile(self, monkeypatch):
        """reasoning_fallback=False 的档案: content None → 直接 "" (不透传 reasoning)"""
        _set_keys(monkeypatch, HSTEST_PLAIN_KEY="sk-plain")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(
            _make_response(None, reasoning_content="hidden"), captured)
        resp = _run(be._chat_impl(
            [{"role": "user", "content": "hi"}], model="hst-plain-x"))
        assert resp.content == ""

    def test_stream_none_delta_falls_back_reasoning(self, monkeypatch):
        _set_keys(monkeypatch, AGNES_API_KEY="sk-agnes")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(
            _make_stream([(None, "a"), ("", "b"), ("text", None)]), captured)
        resp = _run(be.chat_structured_stream(
            [{"role": "user", "content": "hi"}], model="agnes-x"))
        assert resp.content == "abtext"
        assert resp.is_mock is False

    def test_stream_none_delta_no_fallback_profile(self, monkeypatch):
        _set_keys(monkeypatch, HSTEST_PLAIN_KEY="sk-plain")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(
            _make_stream([(None, "secret"), ("text", None)]), captured)
        resp = _run(be.chat_structured_stream(
            [{"role": "user", "content": "hi"}], model="hst-plain-x"))
        assert resp.content == "text"  # reasoning 块不透传

    def test_stream_429_returns_honest_mock(self, monkeypatch):
        """Hermes 同款: 提供商故障必须诚实报错, 不能假字符串伪装成功"""
        _set_keys(monkeypatch, AGNES_API_KEY="sk-agnes")
        be = _make_backend()
        captured = []
        async def _fail(**kwargs):
            captured.append(kwargs)
            raise Exception("Error code: 429 - rate limit")
        be.openrouter_client = SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=_fail)))
        resp = _run(be.chat_structured_stream(
            [{"role": "user", "content": "hi"}], model="agnes-x"))
        assert resp.is_mock is True
        assert "流式调用失败" in resp.content


# ═══ 3. temperature 三态语义 (OMIT 哨兵真省略 — P0 修复固定) ═══

class TestTemperatureTriState:
    def test_caller_temperature_when_unfixed(self, monkeypatch):
        _set_keys(monkeypatch, AGNES_API_KEY="sk-agnes")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(_make_response("ok"), captured)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           temperature=0.7, model="agnes-x"))
        assert captured[0]["temperature"] == 0.7

    def test_float_fixed_overrides_caller(self, monkeypatch):
        _set_keys(monkeypatch, HSTEST_FIXED_KEY="sk-fixed")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(_make_response("ok"), captured)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           temperature=0.7, model="hst-fixed-x"))
        assert captured[0]["temperature"] == 0.2

    def test_omit_sentinel_omits_field(self, monkeypatch):
        _set_keys(monkeypatch, HSTEST_OMIT_KEY="sk-omit")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(_make_response("ok"), captured)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           temperature=0.7, model="hst-omit-x"))
        assert "temperature" not in captured[0]  # 三态: 哨兵 → 字段不存在

    def test_omit_sentinel_omits_field_stream(self, monkeypatch):
        _set_keys(monkeypatch, HSTEST_OMIT_KEY="sk-omit")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(_make_stream([("ok", None)]), captured)
        _run(be.chat_structured_stream(
            [{"role": "user", "content": "hi"}], model="hst-omit-x"))
        assert "temperature" not in captured[0]


# ═══ 4. hook 接线 (extra_body 进 SDK extra_body=, 不进顶层 kwargs — P0 修复固定) ═══

class TestHookWiring:
    def test_extra_body_into_sdk_extra_body(self, monkeypatch):
        _set_keys(monkeypatch, HSTEST_HOOK_KEY="sk-hook")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(_make_response("ok"), captured)
        _run(be._chat_impl([{"role": "user", "content": "hi"}], model="hst-hook-x"))
        payload = captured[0]
        assert payload.get("extra_body", {}).get("reasoning") == {"effort": "low"}
        assert "reasoning" not in payload  # 顶层未知 kwarg 会 TypeError

    def test_kwargs_extras_split_correctly(self, monkeypatch):
        _set_keys(monkeypatch, HSTEST_HOOK_KEY="sk-hook")
        be = _make_backend()
        captured = []
        be.openrouter_client = _stub_client(_make_response("ok"), captured)
        _run(be._chat_impl([{"role": "user", "content": "hi"}], model="hst-hook-x"))
        payload = captured[0]
        assert payload.get("top_custom") == 1            # 顶层 kwargs 保持顶层
        assert payload.get("extra_body", {}).get("body_custom") == 2  # body 归 extra_body

    def test_default_hooks_leave_payload_clean(self, monkeypatch):
        _set_keys(monkeypatch, DEEPSEEK_API_KEY="sk-ds")
        be = _make_backend()
        captured = []
        be.deepseek_client = _stub_client(_make_response("ok"), captured)
        _run(be._chat_impl([{"role": "user", "content": "hi"}], model="deepseek-chat"))
        payload = captured[0]
        assert "extra_body" not in payload               # 默认空 hook 不注入垃圾 key
        assert payload["model"] == "deepseek-chat"       # model_attr 读取
        assert payload["temperature"] == 0.7

    def test_model_passthrough_target_kept(self, monkeypatch):
        _set_keys(monkeypatch, OPENROUTER_API_KEY="sk-or")
        be = _make_backend()
        captured = []
        be.openrouter_real_client = _stub_client(_make_response("ok"), captured)
        _run(be._chat_impl([{"role": "user", "content": "hi"}],
                           model="anthropic/claude-sonnet-5"))
        assert captured[0]["model"] == "anthropic/claude-sonnet-5"


# ═══ 5. fetch_models 网络契约 (Hermes 同款: monkeypatch urllib 边界) ═══

class _FakeResp:
    def __init__(self, data):
        self._d = json.dumps(data).encode()
    def read(self):
        return self._d
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class TestFetchModelsContract:
    def test_200_parses_data_ids(self):
        profile = ProviderProfile(name="fm1", env_vars=("FM1_KEY",),
                                  base_url="https://fm1.example/v1")
        def _fake(req, **kw):
            return _FakeResp({"data": [{"id": "m1"}, {"id": "m2"}, {"x": 1}]})
        with patch("urllib.request.urlopen", _fake):
            assert profile.fetch_models(api_key="sk") == ["m1", "m2"]

    def test_403_retries_with_browser_ua(self):
        profile = ProviderProfile(name="fm2", env_vars=("FM2_KEY",),
                                  base_url="https://fm2.example/v1")
        import urllib.error
        uas = []
        def _fake(req, **kw):
            ua = req.headers.get("User-agent")
            uas.append(ua)
            if ua.startswith("xiaolei-agent"):
                raise urllib.error.HTTPError(req.full_url, 403, "WAF", {}, None)
            return _FakeResp({"data": [{"id": "m9"}]})
        with patch("urllib.request.urlopen", _fake):
            assert profile.fetch_models(api_key="sk") == ["m9"]
        assert uas[0].startswith("xiaolei-agent")
        assert uas[1].startswith("Mozilla")

    def test_both_403_returns_none(self):
        profile = ProviderProfile(name="fm3", env_vars=("FM3_KEY",),
                                  base_url="https://fm3.example/v1")
        import urllib.error
        calls = []
        def _fake(req, **kw):
            calls.append(1)
            raise urllib.error.HTTPError(req.full_url, 403, "WAF", {}, None)
        with patch("urllib.request.urlopen", _fake):
            assert profile.fetch_models(api_key="sk") is None
        assert len(calls) == 2  # 双 UA 各试一次

    def test_health_check_disabled_skips_network(self):
        profile = ProviderProfile(name="fm4", env_vars=("FM4_KEY",),
                                  base_url="https://fm4.example/v1",
                                  supports_health_check=False)
        def _boom(req, **kw):
            raise AssertionError("supports_health_check=False 不应访问网络")
        with patch("urllib.request.urlopen", _boom):
            assert profile.fetch_models(api_key="sk") is None

    def test_custom_base_url_wins_over_models_url(self):
        profile = ProviderProfile(name="fm5", env_vars=("FM5_KEY",),
                                  base_url="https://fm5.example/v1",
                                  models_url="https://fm5.example/custom-models")
        urls = []
        def _fake(req, **kw):
            urls.append(req.full_url)
            return _FakeResp({"data": [{"id": "m"}]})
        with patch("urllib.request.urlopen", _fake):
            profile.fetch_models(api_key="sk", base_url="https://proxy.example/v1")
        assert urls == ["https://proxy.example/v1/models"]

    def test_models_url_used_when_base_is_default(self):
        profile = ProviderProfile(name="fm6", env_vars=("FM6_KEY",),
                                  base_url="https://fm6.example/v1",
                                  models_url="https://fm6.example/custom-models")
        urls = []
        def _fake(req, **kw):
            urls.append(req.full_url)
            return _FakeResp({"data": [{"id": "m"}]})
        with patch("urllib.request.urlopen", _fake):
            profile.fetch_models(api_key="sk", base_url="https://fm6.example/v1")
        assert urls == ["https://fm6.example/custom-models"]

    def test_default_headers_applied_to_all_attempts(self):
        profile = ProviderProfile(name="fm7", env_vars=("FM7_KEY",),
                                  base_url="https://fm7.example/v1",
                                  default_headers={"X-Api-Label": "abc"})
        import urllib.error
        seen = []
        def _fake(req, **kw):
            seen.append(req.headers)
            if req.headers.get("User-agent", "").startswith("xiaolei-agent"):
                raise urllib.error.HTTPError(req.full_url, 403, "WAF", {}, None)
            return _FakeResp({"data": [{"id": "m"}]})
        with patch("urllib.request.urlopen", _fake):
            assert profile.fetch_models(api_key="sk") == ["m"]
        assert all(h.get("X-api-label") == "abc" for h in seen)  # 每次尝试都带 header


# ═══ 6. check_env 脱敏契约 ═══

class TestCheckEnvMasking:
    def test_long_key_prefixed(self, monkeypatch):
        _set_keys(monkeypatch, AGNES_API_KEY="sk-1234567890")
        result = check_env()
        assert result["llm_ok"] is True
        assert result["profiles"]["Agnes"] == "sk-12345..."  # key[:8] + "..."

    def test_short_key_not_exposed(self, monkeypatch):
        """P1 修复固定: 短 key 不再整串暴露"""
        _set_keys(monkeypatch, AGNES_API_KEY="sk-ab")
        result = check_env()
        assert result["profiles"]["Agnes"] == "<8>"
        assert "sk-ab" not in result["profiles"].values()

    def test_no_keys_honest(self, monkeypatch):
        _set_keys(monkeypatch)
        result = check_env()
        assert result["llm_ok"] is False
        assert result["providers"] == []


# ═══ 7. 凭据 dotenv 层 (O4: 对标 Hermes load_hermes_dotenv / save_env_value) ═══

from core.engine import dotenv_loader as dlv  # noqa: E402
from pathlib import Path  # noqa: E402


class TestDotenvCredentialLayer:
    """加载序/优先级/upsert 语义 — monkeypatch dotenv 边界, 不打真实文件系统家目录"""

    def _fake_env_files(self, monkeypatch, tmp_path, user_env=None, op_env=None):
        """重定向 XIAOLEI_STATE_DIR + 预置文件 + 记录 load_dotenv 调用"""
        state = tmp_path / "state"
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(state))
        (state / ".env").parent.mkdir(parents=True, exist_ok=True)
        if user_env is not None:
            (state / ".env").write_text(user_env, encoding="utf-8")
        if op_env is not None:
            (state / ".op.env").write_text(op_env, encoding="utf-8")
        calls = []

        def _fake(path=None, **kw):
            calls.append((Path(path), kw.get("override")))
            return Path(path).is_file() if path else False

        monkeypatch.setattr(dlv, "load_dotenv", _fake)
        return calls

    def test_load_order_user_wins_over_shell(self, monkeypatch, tmp_path):
        """Hermes 语义: 用户 .env override=True, 项目 .env 仅补缺"""
        calls = self._fake_env_files(
            monkeypatch, tmp_path,
            user_env="AGNES_API_KEY=user-key\n",
        )
        proj = tmp_path / "proj.env"
        proj.write_text("DEEPSEEK_API_KEY=proj-key\n", encoding="utf-8")
        loaded = dlv.load_credential_env(project_env=proj)
        assert [Path(p) for p, _ in calls] == [dlv.user_env_path(), proj]
        assert [ov for _, ov in calls] == [True, False]
        assert loaded == [dlv.user_env_path(), proj]

    def test_project_env_overrides_shell_when_no_user_env(self, monkeypatch, tmp_path):
        """无用户级 .env 时, 项目 .env override=True (旧 load_dotenv() 行为保留)"""
        calls = self._fake_env_files(monkeypatch, tmp_path)
        proj = tmp_path / "proj.env"
        proj.write_text("AGNES_API_KEY=x\n", encoding="utf-8")
        dlv.load_credential_env(project_env=proj)
        assert [ov for _, ov in calls] == [True]  # 只加载项目文件

    def test_op_env_never_overrides(self, monkeypatch, tmp_path):
        """op.env 引导 token 必须 override=False"""
        calls = self._fake_env_files(
            monkeypatch, tmp_path,
            user_env="A=1\n", op_env="OP_SERVICE_ACCOUNT_TOKEN=tok\n")
        dlv.load_credential_env()
        assert [ov for _, ov in calls] == [True, False]

    def test_get_env_value_prefer_dotenv(self, monkeypatch, tmp_path):
        """文件值 > 进程 os.environ (防旧 shell 导出盖新 key)"""
        self._fake_env_files(monkeypatch, tmp_path,
                              user_env="MYKEY=from-file\n")
        monkeypatch.setenv("MYKEY", "from-shell")
        assert dlv.get_env_value_prefer_dotenv("MYKEY") == "from-file"

    def test_get_env_value_prefer_dotenv_falls_back(self, monkeypatch, tmp_path):
        self._fake_env_files(monkeypatch, tmp_path)
        monkeypatch.setenv("MYKEY2", "only-shell")
        assert dlv.get_env_value_prefer_dotenv("MYKEY2") == "only-shell"


class TestSaveEnvValue:
    """upsert 语义 (Hermes save_env_value 同款, 门写 0600)"""

    def _state(self, monkeypatch, tmp_path):
        state = tmp_path / "st"
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(state))
        return state / ".env"

    def test_new_key_appended(self, monkeypatch, tmp_path):
        path = self._state(monkeypatch, tmp_path)
        assert dlv.save_env_value("NEW_KEY", "v1") == path
        assert path.read_text(encoding="utf-8").splitlines() == ["NEW_KEY=v1"]

    def test_upsert_replaces_not_duplicates(self, monkeypatch, tmp_path):
        path = self._state(monkeypatch, tmp_path)
        dlv.save_env_value("K", "old")
        dlv.save_env_value("K", "new")
        assert path.read_text(encoding="utf-8").splitlines() == ["K=new"]

    def test_export_style_line_replaced(self, monkeypatch, tmp_path):
        """Hermes 同款: 匹配 export KEY= 形态, 防删后复活"""
        path = self._state(monkeypatch, tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("export K=old\nB=1\n", encoding="utf-8")
        dlv.save_env_value("K", "new")
        lines = path.read_text(encoding="utf-8").splitlines()
        assert lines == ["K=new", "B=1"]

    def test_special_value_quoted(self, monkeypatch, tmp_path):
        path = self._state(monkeypatch, tmp_path)
        dlv.save_env_value("K", "a b$c")
        text = path.read_text(encoding="utf-8")
        assert "K='a b$c'" in text  # 单引号包裹 (空格/触发 shell 解析字符)

    def test_bad_key_rejected(self, monkeypatch, tmp_path):
        self._state(monkeypatch, tmp_path)
        with pytest.raises(ValueError):
            dlv.save_env_value("BAD KEY!", "x")

    def test_dir_created_0700_file_0600(self, monkeypatch, tmp_path):
        import stat
        path = self._state(monkeypatch, tmp_path)
        dlv.save_env_value("K", "v")
        if os.name == "posix":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    def test_config_tools_mocks_print(self, monkeypatch, tmp_path):
        """/config set 后端链路: save_env_value + 脱敏 (不打印明文)"""
        import asyncio
        self._state(monkeypatch, tmp_path)
        captured = []
        monkeypatch.setattr("builtins.print", lambda *a, **k: captured.append(" ".join(map(str, a))))
        from cli.config_tools import ConfigTools
        asyncio.run(ConfigTools.set_config("AGNES_API_KEY", "sk-0123456789"))
        out = "\n".join(captured)
        assert "sk-0123456789" not in out          # 明文不出终端
        assert "sk-01234..." in out                   # 脱敏形态展示
