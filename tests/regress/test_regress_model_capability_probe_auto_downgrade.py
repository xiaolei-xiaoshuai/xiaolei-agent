"""P2-5: 模型能力探测与自动降级 — 回归守卫

覆盖：
1. probe_capabilities() 对已知模型返回正确能力字段
2. probe_capabilities() 对未知模型回退兜底（不抛异常）
3. 同一 model 仅探测一次，后续命中缓存
4. adjust_params_for_model() 按 profile default_max_tokens 封顶 max_tokens
5. adjust_params_for_model() temperature_omitted 时温度返回 None
6. should_use_thinking() 对思考/非思考模型返回正确布尔值
7. 缓存污染隔离：不同 model 独立缓存
"""

import types

import core.engine.llm_backend as lb
from core.engine import provider_profiles as pp


class _FakeProfile:
    """构造一个最小化的 ProviderProfile 替身用于单元测试。"""

    def __init__(self, name, model_keyword, reasoning_fallback=False,
                 model_passthrough=False, supports_vision=False,
                 default_max_tokens=None, fixed_temperature=None,
                 supports_health_check=True, available=True, aliases=()):
        self.name = name
        self.model_keyword = model_keyword
        self.reasoning_fallback = reasoning_fallback
        self.model_passthrough = model_passthrough
        self.supports_vision = supports_vision
        self.default_max_tokens = default_max_tokens
        self.fixed_temperature = fixed_temperature
        self.supports_health_check = supports_health_check
        self._available = available
        self.aliases = aliases

    def available(self):
        return self._available

    def supported_reasoning_efforts(self, model=None):
        return ()

    def display(self):
        return self.name


def _route_stub(profiles):
    """返回一个 pp.route 替身：按 model_keyword 子串匹配，否则兜底 fallback_default。"""

    def _route(model: str = ""):
        m = (model or "").lower()
        avail = [p for p in profiles if p.available()]
        if "/" in m:
            for p in avail:
                if p.model_passthrough:
                    return p
        for p in avail:
            if p.model_keyword and p.model_keyword in m:
                return p
        for p in avail:
            if getattr(p, "fallback_default", False):
                return p
        return None

    return _route


def _install_fake_profiles(monkeypatch, profiles):
    """用 monkeypatch 替换 pp.route，不污染全局注册表。"""
    monkeypatch.setattr(pp, "route", _route_stub(profiles))


class TestProbeCapabilities:
    def test_known_thinking_model(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("agnes", "agnes", reasoning_fallback=True,
                         default_max_tokens=4096, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        caps = lb.probe_capabilities("agnes-3.0-flash")
        assert caps["provider"] == "agnes"
        assert caps["reasoning"] is True
        assert caps["passthrough"] is False
        assert caps["vision"] is False
        assert caps["max_tokens"] == 4096
        assert caps["temperature_omitted"] is False
        assert caps["available"] is True

    def test_non_thinking_model(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("deepseek", "deepseek", reasoning_fallback=False,
                         default_max_tokens=8192, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        caps = lb.probe_capabilities("deepseek-chat")
        assert caps["provider"] == "deepseek"
        assert caps["reasoning"] is False
        assert caps["max_tokens"] == 8192
        assert caps["available"] is True

    def test_temperature_omitted_model(self, monkeypatch):
        from core.engine.provider_base import OMIT_TEMPERATURE
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("kimi", "kimi", reasoning_fallback=False,
                         default_max_tokens=8192,
                         fixed_temperature=OMIT_TEMPERATURE, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        caps = lb.probe_capabilities("kimi-k2")
        assert caps["temperature_omitted"] is True

    def test_unknown_model_falls_back_conservative(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [])
        lb._PROBE_CAP_CACHE.clear()
        caps = lb.probe_capabilities("totally-unknown-model")
        # 无档案匹配 → 保守兜底
        assert caps["provider"] == "default"
        assert caps["reasoning"] is False
        assert caps["available"] is False
        assert caps["max_tokens"] is None

    def test_cache_hit_returns_same_object(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("agnes", "agnes", reasoning_fallback=True,
                         default_max_tokens=4096, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        c1 = lb.probe_capabilities("agnes-3.0-flash")
        c2 = lb.probe_capabilities("agnes-3.0-flash")
        assert c1 is c2  # 同一 dict 对象，命中缓存

    def test_different_models_independent_cache(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("agnes", "agnes", reasoning_fallback=True,
                         default_max_tokens=4096, available=True),
            _FakeProfile("deepseek", "deepseek", reasoning_fallback=False,
                         default_max_tokens=8192, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        c1 = lb.probe_capabilities("agnes-flash")
        c2 = lb.probe_capabilities("deepseek-chat")
        assert c1 is not c2
        assert c1["reasoning"] is True
        assert c2["reasoning"] is False


class TestAdjustParamsForModel:
    def test_max_tokens_capped_by_profile(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("agnes", "agnes", reasoning_fallback=True,
                         default_max_tokens=4096, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        temp, max_tok = lb.adjust_params_for_model(
            "agnes-flash", temperature=0.7, max_tokens=32768)
        assert temp == 0.7
        assert max_tok == 4096  # 被 profile 上限封顶

    def test_max_tokens_unchanged_when_below_profile_cap(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("deepseek", "deepseek", reasoning_fallback=False,
                         default_max_tokens=8192, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        temp, max_tok = lb.adjust_params_for_model(
            "deepseek-chat", temperature=0.7, max_tokens=4000)
        assert temp == 0.7
        assert max_tok == 4000  # 低于上限，不变

    def test_temperature_omitted_returns_none(self, monkeypatch):
        from core.engine.provider_base import OMIT_TEMPERATURE
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("kimi", "kimi", reasoning_fallback=False,
                         default_max_tokens=8192,
                         fixed_temperature=OMIT_TEMPERATURE, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        temp, max_tok = lb.adjust_params_for_model(
            "kimi-k2", temperature=0.7, max_tokens=8192)
        assert temp is None  # temperature 由 provider 管理，不发送
        assert max_tok == 8192

    def test_no_profile_no_adjustment(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [])
        lb._PROBE_CAP_CACHE.clear()
        temp, max_tok = lb.adjust_params_for_model(
            "unknown-model", temperature=0.7, max_tokens=32768)
        assert temp == 0.7
        assert max_tok == 32768  # 无档案，不做调整

    def test_none_model_safe(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [])
        lb._PROBE_CAP_CACHE.clear()
        temp, max_tok = lb.adjust_params_for_model(None, temperature=0.7, max_tokens=32768)
        assert temp == 0.7
        assert max_tok == 32768


class TestShouldUseThinking:
    def test_thinking_model_returns_true(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("agnes", "agnes", reasoning_fallback=True,
                         default_max_tokens=4096, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        assert lb.should_use_thinking("agnes-3.0-flash") is True

    def test_non_thinking_model_returns_false(self, monkeypatch):
        _install_fake_profiles(monkeypatch, [
            _FakeProfile("deepseek", "deepseek", reasoning_fallback=False,
                         default_max_tokens=8192, available=True),
        ])
        lb._PROBE_CAP_CACHE.clear()
        assert lb.should_use_thinking("deepseek-chat") is False
