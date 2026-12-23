"""回归守卫: 聚合网关型档案 (model_passthrough=True) 的窗口解析 (2026-11-27).

## 现场

freellmapi 插件登记 `default_model="auto"` (网关虚拟路由模型), 切到该模型后
`resolve_window_budget_with_source(model="auto")` 家族知识库查不到 "auto" →
掉 12000 兜底 + WARNING「模型 'auto' 无法从配置或家族知识库解析」。

## 根因

`_resolve_passthrough_window` 旧实现只做 `get_profile(model)` — 把**模型名**
当**档案名**查, "auto" 不是任何档案名 → 永远返回 None → 掉 12000。

## 修法

`_resolve_passthrough_window` 改为: 先 `route(model)` 拿档案 (与 llm_backend
同一路由链), 再遍历该档案的 `fallback_models` 里第一个能按家族推窗口的目标,
用它的窗口 + `passthrough[model]→family` 标签。model=None 时读 model_store
当前选择 (provider 兜底)。全部推不出 → None (调用方照旧掉 12000 + WARNING)。

守卫:
1. `resolve("auto")` 走 passthrough 标签, 不再 12000 兜底;
2. `resolve(None)` 经 model_store (freellmapi/auto) 同样走 passthrough;
3. 已知家族 (agnes-3.0-flash) 仍走家族 KB, 不受影响;
4. 非 passthrough 档案 (deepseek) 的 default_model 仍走家族 KB;
5. 档案无 fallback_models 且 default 推不出 → 掉 12000 兜底 (行为不变)。
"""
import logging
import os

import pytest

from core.multi_agent_v2.agents import context_budget as cb
from core.multi_agent_v2.agents.context_budget import (
    resolve_window_budget_with_source,
    _resolve_passthrough_window,
)


class _FakeGwProfile:
    """封闭宇宙替身: 真 freellmapi 档案是**插件桥接** (_bridged_from_plugin=True),
    而 hermetic 测试宇宙不 boot 插件层 → 注册表里根本没有 freellmapi, 设
    FREELLMAPI_API_KEY 也不会让它出现。用同形状 fake 顶替 route: passthrough
    档案 + 一个能按家族推窗口的 fallback 目标 (claude-sonnet-4-5), 行为与真档案
    的 route/fallback 语义一致。"""
    model_passthrough = True
    fallback_models = ("claude-sonnet-4-5",)
    default_model = ""


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    monkeypatch.delenv("XIAOLEI_WINDOW_TOKEN_BUDGET", raising=False)


@pytest.fixture(autouse=True)
def _freellmapi_available(monkeypatch):
    """封闭宇宙清空了 FREELLMAPI_API_KEY → 档案 available()=False → route 拿不到。

    设一个假 key 让档案可用 (只影响 availability 判定, 不发真请求)。
    autouse: 所有本文件测试都需要 freellmapi 档案在注册表里。
    """
    monkeypatch.setenv("FREELLMAPI_API_KEY", "test-key")


@pytest.fixture
def empty_cfg(monkeypatch):
    monkeypatch.setattr(
        cb, "_load_window_config",
        lambda: {"default_model": "", "model_context_windows": {}},
    )
    yield


class TestPassthroughResolution:
    def test_auto_model_uses_passthrough_window(self, empty_cfg, monkeypatch):
        """'auto' 虚拟模型 → 走档案 fallback_models 推窗口, 不再 12000 兜底。

        封闭宇宙没有真 freellmapi 档案 (插件桥接, 不 boot 插件层) → 用 _FakeGwProfile
        顶替 route, 保住「passthrough 档案 → 首个可推窗口 fallback」的解析语义。"""
        monkeypatch.setenv("FREELLMAPI_API_KEY", "test-key")
        monkeypatch.setattr(
            "core.engine.model_store.load_selection", lambda: ("auto", "freellmapi"))
        monkeypatch.setattr(
            "core.engine.provider_registry.route", lambda m: _FakeGwProfile())
        tokens, source = resolve_window_budget_with_source("auto")
        assert source.startswith("model_window_kb:passthrough[auto]"), \
            f"auto 必须走 passthrough 标签, 实得: {source}"
        assert tokens > 12000, "passthrough 窗口必须大于 12000 兜底"

    def test_none_model_via_model_store_uses_passthrough(self, empty_cfg, monkeypatch):
        """model=None + model_store 选了 freellmapi/auto → 同样走 passthrough。

        None 路径读 model_store 拿 model="auto", 再经 route (此处 _FakeGwProfile
        顶替) 解析档案 → 首个可推窗口 fallback。"""
        monkeypatch.setenv("FREELLMAPI_API_KEY", "test-key")
        monkeypatch.setattr(
            "core.engine.model_store.load_selection", lambda: ("auto", "freellmapi"))
        monkeypatch.setattr(
            "core.engine.provider_registry.route", lambda m: _FakeGwProfile())
        tokens, source = resolve_window_budget_with_source(None)
        assert source.startswith("model_window_kb:passthrough[auto]"), \
            f"None 经 model_store=auto 必须走 passthrough, 实得: {source}"
        assert tokens > 12000

    def test_known_family_still_wins(self, empty_cfg, monkeypatch):
        """已知家族 (agnes-3.0-flash) 仍走家族 KB, passthrough 不干扰。"""
        monkeypatch.setattr(
            "core.engine.model_store.load_selection", lambda: (None, ""))
        tokens, source = resolve_window_budget_with_source("agnes-3.0-flash")
        assert "passthrough" not in source, "agnes 家族 KB 命中不应走 passthrough"
        assert tokens >= 400_000

    def test_deepseek_default_uses_family_kb(self, empty_cfg, monkeypatch):
        """非 passthrough 档案 (deepseek) 的 default_model 走家族 KB。"""
        monkeypatch.setattr(
            "core.engine.model_store.load_selection", lambda: ("deepseek-chat", "deepseek"))
        tokens, source = resolve_window_budget_with_source("deepseek-chat")
        assert source == "model_window_kb:deepseek", \
            f"deepseek-chat 必须走家族 KB, 实得: {source}"

    def test_no_profile_still_falls_back_to_12000(self, empty_cfg, monkeypatch, caplog):
        """无档案命中 (如纯配置模型) → 照旧掉 12000 + WARNING (行为不变)。"""
        monkeypatch.setattr(
            "core.engine.model_store.load_selection", lambda: (None, ""))
        monkeypatch.setattr(
            cb, "_resolve_passthrough_window", lambda *a, **k: None)
        with caplog.at_level(logging.WARNING, logger=cb.logger.name):
            tokens, source = resolve_window_budget_with_source("unknown-model-x9")
        assert source == "fallback:12000"
        assert any("12000" in r.getMessage() for r in caplog.records)


class TestResolvePassthroughDirect:
    def test_passthrough_with_no_fallbacks_and_no_default(self, monkeypatch):
        """档案 fallback_models 空 + default_model 空 → 返回 None (掉兜底)。"""
        class _FakeProfile:
            model_passthrough = True
            fallback_models = ()
            default_model = ""

        monkeypatch.setattr(
            "core.engine.provider_registry.route", lambda m: _FakeProfile())
        assert _resolve_passthrough_window("some-model") is None

    def test_passthrough_uses_first_resolvable_fallback(self, monkeypatch):
        """fallback_models 里第一个推不出、第二个推得出 → 用第二个。"""
        class _FakeProfile:
            model_passthrough = True
            fallback_models = ("totally-unknown-model", "claude-sonnet-4-5")
            default_model = ""

        monkeypatch.setattr(
            "core.engine.provider_registry.route", lambda m: _FakeProfile())
        result = _resolve_passthrough_window("auto")
        assert result is not None
        tokens, label = result
        assert "claude" in label, f"应命中 claude 家族, 实得: {label}"
        assert tokens > 100_000

    def test_passthrough_none_model_uses_provider_from_model_store(self, monkeypatch):
        """model=None → 读 model_store 的 provider 兜底查档案 (get_profile 分支)。

        封闭宇宙替身: route('auto') → None 模拟「路由不命中虚拟模型名」, 让
        get_profile('freellmapi') → _FakeGwProfile (真档案是插件桥接, 本宇宙没有)
        的 provider 兜底分支真实被执行。"""
        monkeypatch.setenv("FREELLMAPI_API_KEY", "test-key")
        monkeypatch.setattr(
            "core.engine.model_store.load_selection",
            lambda: ("auto", "freellmapi"))
        monkeypatch.setattr("core.engine.provider_registry.route", lambda m: None)
        monkeypatch.setattr(
            "core.engine.provider_registry.get_profile", lambda n: _FakeGwProfile())
        result = _resolve_passthrough_window(None)
        assert result is not None, "None model + provider=freellmapi 应走 passthrough"
        _tokens, label = result
        assert label.startswith("passthrough[")
