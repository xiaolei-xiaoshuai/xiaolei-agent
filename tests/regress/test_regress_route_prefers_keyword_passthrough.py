"""回归守卫: route() 对多个 passthrough 档案应优先匹配 model_keyword；
switch_model() 不应因 "qwen" 在模型名里而拒绝某个 local_* 提供商。

## 现场 / 动机 (2026-12-06)

用户添加 `~/.xiaolei/plugins/models/local_qwen4.json` (model_passthrough=true,
model_keyword="qwen4", default_model="unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M")。
模型能在 /model 和 Ctrl O 面板中看到，但选中后 switch_model() 拒绝，日志
"目标本地 Ollama/LM Studio 不可用"。

根因有二：
1. route() 遇含 '/' 的模型名，返回第一个 model_passthrough=True 的档案。
   freellmapi (keyword='') 在 local_qwen4 (keyword='qwen4') 之前注册，因而
   抢占路由 → route 返回 freellmapi 而非 local_qwen4。
2. switch_model() 的 _wants_local 守卫包含 `(_local is None and "qwen" in
   model.lower())`：即便 route 返回 local_qwen4，因本地 Ollama 档案未注册
   (_local is None) 且模型名含 "qwen"，仍被当作“想切本地 Ollama”而拒绝。

修法：
- route(): 含 '/' 时，先在 passthrough 档案中找 model_keyword 命中的；
  无命中再退回第一个 passthrough 档案。
- switch_model(): _wants_local 的第二条只在 routed 非 local_* 提供商时生效。

## 契约

1. 多个 passthrough 档案，模型名含 '/' 且命中某档案 model_keyword → route 返回该档案。
2. 多个 passthrough 档案，模型名含 '/' 且无 keyword 命中 → route 返回第一个 passthrough 档案。
3. route 返回 local_qwen4，模型名含 "qwen"，本地 Ollama 档案未注册 → switch_model 不拒绝。
4. route 返回 "local" (Ollama) 且本地档案不可用 → switch_model 仍拒绝（旧行为保留）。
"""

import os

import pytest


@pytest.fixture(autouse=True)
def _reset_registry():
    """provider_registry 是模块级单例，跨用例清空，防污染。"""
    from core.engine import provider_registry as pr
    pr._registry.clear()
    yield
    pr._registry.clear()


def _make_profile(name, keyword="", passthrough=False, fallback_default=False,
                  env_var="TEST_KEY", available=True):
    """构造 ProviderProfile 并注册；env_var 设置后 available()=True。"""
    from core.engine.provider_base import ProviderProfile
    p = ProviderProfile(
        name=name,
        model_keyword=keyword,
        model_passthrough=passthrough,
        fallback_default=fallback_default,
        env_vars=(env_var,),
        default_model=f"{name}-model",
    )
    if available:
        os.environ[env_var] = "test-key-value"
    else:
        os.environ.pop(env_var, None)
    from core.engine.provider_registry import register_provider
    register_provider(p)
    return p


class TestRoutePrefersKeywordPassthrough:
    def test_keyword_passthrough_wins_over_plain(self):
        """两个 passthrough 档案：keyword 命中的应优先（local_qwen4 > freellmapi）。"""
        _make_profile("freellmapi", keyword="", passthrough=True, fallback_default=True)
        _make_profile("local_qwen4", keyword="qwen4", passthrough=True, fallback_default=True)

        from core.engine import provider_profiles as pp
        r = pp.route("unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M")
        assert r is not None, "route 不应返回 None"
        assert r.name == "local_qwen4", f"期望 local_qwen4，实际 {r.name}"

    def test_no_keyword_falls_back_to_first_passthrough(self):
        """无 keyword 命中时，返回第一个 passthrough 档案（原行为保留）。"""
        _make_profile("freellmapi", keyword="", passthrough=True, fallback_default=True)
        _make_profile("otherpassthru", keyword="", passthrough=True, fallback_default=True)

        from core.engine import provider_profiles as pp
        r = pp.route("auto/some-model")
        assert r is not None
        assert r.name == "freellmapi", f"期望 freellmapi（第一个 passthrough），实际 {r.name}"

    def test_non_passthrough_not_chosen_for_slash_model(self):
        """含 '/' 的模型名，非 passthrough 档案不应被选中（即使 keyword 命中）。"""
        _make_profile("deepseek", keyword="deepseek", passthrough=False, fallback_default=False)
        _make_profile("freellmapi", keyword="", passthrough=True, fallback_default=True)

        from core.engine import provider_profiles as pp
        r = pp.route("deepseek/some-model")
        assert r is not None
        assert r.name == "freellmapi", f"期望 freellmapi（passthrough），实际 {r.name}"


class TestSwitchModelDoesNotRejectLocalProvider:
    def test_local_qwen4_not_treated_as_ollama(self):
        """route 返回 local_qwen4（local_* 前缀），模型名含 qwen，本地 Ollama 未注册：
        switch_model 不应拒绝，应允许切换。"""
        _make_profile("local_qwen4", keyword="qwen4", passthrough=True, fallback_default=True)
        # 不注册 "local" (Ollama) 档案

        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        # 清空连续失败计数，避免熔断干扰
        router._consecutive_failures = 0
        ok = router.switch_model("unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M")
        assert ok is True, "switch_model 不应拒绝 local_qwen4"
        assert router.get_model() == "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"

    def test_local_ollama_still_rejected_when_unavailable(self):
        """route 返回 "local" (Ollama) 且本地档案不可用：switch_model 仍拒绝（旧行为保留）。"""
        _make_profile("local", keyword="", passthrough=False, fallback_default=True, available=False)

        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        router._consecutive_failures = 0
        ok = router.switch_model("qwen3:8b")
        assert ok is False, "本地 Ollama 不可用时 switch_model 应拒绝"
