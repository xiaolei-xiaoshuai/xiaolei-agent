"""守卫: XIAOLEI_THINKING_BUDGET 环境变量控制 LLM 思考预算 (P0)。

## 为什么要有这个

用户需要通过环境变量控制 LLM 的思考 token 预算，而不改代码。
基类 `ProviderProfile.build_extra_body()` 读取 `XIAOLEI_THINKING_BUDGET`，
若为正整数则注入 `{"thinking_budget_tokens": N}` 到请求的 extra_body；
bonsai 保留 `BONSAI_THINKING_BUDGET` 向后兼容，但优先 XIAOLEI_THINKING_BUDGET。
"""

import os

import pytest

from core.engine.provider_base import ProviderProfile
from core.engine.providers.bonsai import BonsaiLlamaServerProfile


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("XIAOLEI_THINKING_BUDGET", raising=False)
    monkeypatch.delenv("BONSAI_THINKING_BUDGET", raising=False)
    yield
    monkeypatch.delenv("XIAOLEI_THINKING_BUDGET", raising=False)
    monkeypatch.delenv("BONSAI_THINKING_BUDGET", raising=False)


def _make_profile() -> ProviderProfile:
    return ProviderProfile(
        name="test-provider",
        api_mode="chat_completions",
    )


def test_budget_unset_returns_empty():
    """未设置 XIAOLEI_THINKING_BUDGET → extra_body 为空。"""
    prof = _make_profile()
    assert prof.build_extra_body() == {}


def test_budget_512_injects_tokens():
    """XIAOLEI_THINKING_BUDGET=512 → {"thinking_budget_tokens": 512}。"""
    os.environ["XIAOLEI_THINKING_BUDGET"] = "512"
    prof = _make_profile()
    assert prof.build_extra_body() == {"thinking_budget_tokens": 512}


def test_budget_non_numeric_returns_empty():
    """XIAOLEI_THINKING_BUDGET=abc → extra_body 为空。"""
    os.environ["XIAOLEI_THINKING_BUDGET"] = "abc"
    prof = _make_profile()
    assert prof.build_extra_body() == {}


def test_budget_empty_string_returns_empty():
    """XIAOLEI_THINKING_BUDGET="" → extra_body 为空。"""
    os.environ["XIAOLEI_THINKING_BUDGET"] = ""
    prof = _make_profile()
    assert prof.build_extra_body() == {}


def _make_bonsai() -> BonsaiLlamaServerProfile:
    return BonsaiLlamaServerProfile(
        name="bonsai",
        display_name="Ternary-Bonsai(本地fork)",
        env_vars=(),
        base_url_env="BONSAI_BASE_URL",
        base_url="http://localhost:8080",
        model_env="BONSAI_MODEL",
        default_model="bonsai-model",
        model_keyword="bonsai",
        model_passthrough=False,
        force_non_stream=True,
    )


def test_bonsai_prefers_xiaolei_over_bonsai():
    """Bonsai: XIAOLEI_THINKING_BUDGET 优先于 BONSAI_THINKING_BUDGET。"""
    os.environ["XIAOLEI_THINKING_BUDGET"] = "256"
    os.environ["BONSAI_THINKING_BUDGET"] = "1024"
    prof = _make_bonsai()
    assert prof.build_extra_body() == {"thinking_budget_tokens": 256}


def test_bonsai_falls_back_to_bonsai_env():
    """Bonsai: 只有 BONSAI_THINKING_BUDGET 时仍然工作。"""
    os.environ["BONSAI_THINKING_BUDGET"] = "768"
    prof = _make_bonsai()
    assert prof.build_extra_body() == {"thinking_budget_tokens": 768}


def test_bonsai_both_unset_returns_empty():
    """Bonsai: 两个 env 都未设置 → extra_body 为空。"""
    prof = _make_bonsai()
    assert prof.build_extra_body() == {}
