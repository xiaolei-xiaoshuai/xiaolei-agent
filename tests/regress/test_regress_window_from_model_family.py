"""回归守卫: 窗口预算必须"按模型算"，不能靠全局固定数字 (2026-10-21).

## 现场

`config/app_config.json` 里 `llm.window_token_budget = 12000`、`model_context_windows = {}`
→ Agnes 3.0 Flash（官方 **512K**）实际按 **12000** 在跑，相当于 1/40 窗口：

- `xl_e2e4.log`：30 分钟 **23 次**压缩（每 ~10200 token 一次）；
- 每次压缩 = 一次 LLM 摘要调用 + 10~30s，且**把刚读到的结论抹掉**；
- 子代理回头重读同一批文件 → 再压缩 → 4 个全部 600.0s 超时、`write_file` 0 次。

根因不是"某个数字填错"，而是**窗口来自配置常量而不是模型本身**：
换模型/加版本号就又掉回 12000，且旧实现**静默**降级，没人看得见。

## 契约（本文件锁死）

1. 已知模型家族 → 按厂商公布的上下文窗口 × `USABLE_RATIO`（0.8）推导，封顶 40 万；
2. 模型名带 provider 前缀 / `:free` / 日期尾巴 → 归一化后仍能命中家族；
3. 配置里的 per-model 值优先，且支持"配置键是模型名前缀"（`agnes-3.0-flash` 命中 `-2026-01`）；
4. `window_token_budget` 只在**模型家族未登记**时兜底，不再是所有模型的默认值；
5. 真兜底到 12000 时必须打 WARNING（不许静默）；
6. 显式传参仍最高优先（向后兼容）；env 覆盖一切。
"""

import logging

import pytest

from core.engine.model_windows import (
    MAX_USABLE_TOKENS,
    USABLE_RATIO,
    lookup_model_window,
    normalize_model_name,
)
from core.multi_agent_v2.agents import context_budget as cb
from core.multi_agent_v2.agents.context_budget import (
    ContextBudgetManager,
    resolve_window_budget_with_source,
    resolve_window_token_budget,
)


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    monkeypatch.delenv("XIAOLEI_WINDOW_TOKEN_BUDGET", raising=False)


@pytest.fixture
def empty_cfg(monkeypatch):
    monkeypatch.setattr(cb, "_load_window_config", lambda: {})
    return {}


class TestModelFamilyKnowledgeBase:
    def test_agnes_uses_real_window_not_12000(self, empty_cfg):
        tokens, source = resolve_window_budget_with_source("agnes-3.0-flash")
        assert source.startswith("model_window_kb:")
        # 512K × 0.8 = 409600 > 40 万上限 → 封顶
        assert tokens == min(int(512_000 * USABLE_RATIO), MAX_USABLE_TOKENS)
        assert tokens > 100_000, "Agnes 真实窗口 512K，预算不可能还是万级"

    def test_known_families(self, empty_cfg):
        assert lookup_model_window("deepseek-chat")[0] == int(128_000 * 0.8)
        assert lookup_model_window("gpt-4o")[0] == int(128_000 * 0.8)
        assert lookup_model_window("claude-sonnet-4-20250514")[0] == int(200_000 * 0.8)

    def test_huge_window_is_capped(self, empty_cfg):
        """2M 窗口也不把常驻预算堆到天文数字（成本/延迟上限）。"""
        assert lookup_model_window("gemini-2.5-pro")[0] <= MAX_USABLE_TOKENS

    def test_name_normalization(self):
        assert normalize_model_name("openrouter/agnes-3.0-flash:free") == "agnes-3.0-flash"
        assert normalize_model_name("OpenAI/GPT-4o-2024-11-20") == "gpt-4o"
        # 归一化后仍命中家族
        assert lookup_model_window("openrouter/agnes-3.0-flash:free") is not None


class TestConfigStillWins:
    def test_per_model_config_beats_kb(self, monkeypatch):
        monkeypatch.setattr(
            cb, "_load_window_config",
            lambda: {"model_context_windows": {"agnes-3.0-flash": 90_000}},
        )
        assert resolve_window_budget_with_source("agnes-3.0-flash") == (
            90_000, "config.model_context_windows[agnes-3.0-flash]")

    def test_per_model_config_prefix_match(self, monkeypatch):
        """配置写家族名，模型带版本尾巴也能命中（否则换版本就掉回兜底）。"""
        monkeypatch.setattr(
            cb, "_load_window_config",
            lambda: {"model_context_windows": {"agnes-3.0-flash": 70_000}},
        )
        tokens, source = resolve_window_budget_with_source("agnes-3.0-flash-2026-01-15")
        assert tokens == 70_000 and source.startswith("config.model_context_windows")

    def test_global_only_for_unknown_family(self, monkeypatch):
        monkeypatch.setattr(
            cb, "_load_window_config",
            lambda: {"window_token_budget": 30_000, "model_context_windows": {}},
        )
        # 未登记家族 → 全局兜底
        assert resolve_window_budget_with_source("some-local-model") == (
            30_000, "config.window_token_budget(兜底)")
        # 已登记家族 → 按模型算，不被全局常量压住
        tokens, source = resolve_window_budget_with_source("agnes-3.0-flash")
        assert tokens > 30_000 and source.startswith("model_window_kb:")


class TestFallbackIsLoud:
    def test_unknown_model_warns(self, empty_cfg, caplog):
        with caplog.at_level(logging.WARNING):
            tokens, source = resolve_window_budget_with_source("totally-unknown-xyz")
        assert (tokens, source) == (12000, "fallback:12000")
        assert any("12000" in r.getMessage() for r in caplog.records), \
            "掉到 12000 兜底必须告警，旧实现静默就是这次事故的温床"

    def test_bad_config_still_degrades(self, monkeypatch):
        monkeypatch.setattr(
            cb, "_load_window_config",
            lambda: {"window_token_budget": "oops",
                     "model_context_windows": {"m": "oops"}},
        )
        assert resolve_window_token_budget("m") == 12000


class TestPrecedence:
    def test_env_overrides_kb(self, monkeypatch, empty_cfg):
        monkeypatch.setenv("XIAOLEI_WINDOW_TOKEN_BUDGET", "7777")
        assert resolve_window_token_budget("agnes-3.0-flash") == 7777

    def test_explicit_param_overrides_everything(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_WINDOW_TOKEN_BUDGET", "7777")
        mgr = ContextBudgetManager(window_token_budget=3000)
        assert mgr.window_token_budget == 3000
        assert mgr.window_token_budget_source == "explicit"

    def test_manager_records_source_and_derives_chars(self, monkeypatch, empty_cfg):
        monkeypatch.setattr(
            "core.engine.model_store.load_selection",
            lambda: ("agnes-3.0-flash", "agnes"),
        )
        mgr = ContextBudgetManager()
        assert mgr.window_token_budget_source == "model_window_kb:agnes-3.x"
        # chars 口径必须与 token 窗口同量级（2026-10-21 另一条守卫）
        assert mgr.max_context_chars == int(mgr.window_token_budget * 4)


class TestModelDefault:
    def test_config_default_model_used_when_no_selection(self, monkeypatch):
        """没手动选过模型时用 config.llm.default_model 推窗口，而不是掉回 12000。"""
        monkeypatch.setattr(
            "core.engine.model_store.load_selection",
            lambda: (None, None),
        )
        monkeypatch.setattr(
            cb, "_load_window_config",
            lambda: {"default_model": "agnes-3.0-flash"},
        )
        tokens, source = resolve_window_budget_with_source()
        assert tokens > 100_000 and source.startswith("model_window_kb:")
