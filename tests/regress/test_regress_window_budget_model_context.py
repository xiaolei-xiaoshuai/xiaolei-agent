"""回归: 窗口预算锚定模型真实上下文 (P1.5, 2026-10-06).

来源: 用户指出"实际滑动窗口由模型真正上下文决定, 随便弄个模型把上下文改小
就能直接看到真压缩"。旧实现 window_token_budget 硬编码 12000, 与提供商模型
真实上下文无关 → 无法按模型配置, 也无法在真实链路里低成本复现压缩。

守卫:
1. resolve 优先级: env > per-model config > global config > 12000 兜底
2. 显式参数 (window_token_budget=N) 仍覆盖 resolver (向后兼容)
3. 坏配置 (非数字) 静默降级, 永不抛
"""

import json
from pathlib import Path

from core.multi_agent_v2.agents.context_budget import (
    ContextBudgetManager,
    resolve_window_token_budget,
)

_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "app_config.json"
)


class TestResolvePriority:
    def test_env_overrides_everything(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_WINDOW_TOKEN_BUDGET", "7777")
        assert resolve_window_token_budget(model="any-model") == 7777

    def test_per_model_config_beats_global(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XIAOLEI_WINDOW_TOKEN_BUDGET", raising=False)
        monkeypatch.setattr(
            "core.multi_agent_v2.agents.context_budget._load_window_config",
            lambda: {
                "window_token_budget": 1111,
                "model_context_windows": {"small-model": 4000},
            },
        )
        assert resolve_window_token_budget(model="small-model") == 4000
        assert resolve_window_token_budget(model="other") == 1111

    def test_global_config_fallback(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_WINDOW_TOKEN_BUDGET", raising=False)
        monkeypatch.setattr(
            "core.multi_agent_v2.agents.context_budget._load_window_config",
            lambda: {"window_token_budget": 2222},
        )
        assert resolve_window_token_budget(model="m") == 2222

    def test_default_12000_when_nothing_configured(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_WINDOW_TOKEN_BUDGET", raising=False)
        monkeypatch.setattr(
            "core.multi_agent_v2.agents.context_budget._load_window_config",
            lambda: {},
        )
        assert resolve_window_token_budget(model="m") == 12000

    def test_bad_config_silently_degrades(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_WINDOW_TOKEN_BUDGET", raising=False)
        monkeypatch.setattr(
            "core.multi_agent_v2.agents.context_budget._load_window_config",
            lambda: {"window_token_budget": "not-a-number",
                     "model_context_windows": {"m": "oops"}},
        )
        assert resolve_window_token_budget(model="m") == 12000


class TestExplicitParamWins:
    def test_explicit_budget_overrides_resolver(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_WINDOW_TOKEN_BUDGET", "7777")
        mgr = ContextBudgetManager(window_token_budget=3000)
        assert mgr.window_token_budget == 3000

    def test_none_param_triggers_resolver(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_WINDOW_TOKEN_BUDGET", "5555")
        mgr = ContextBudgetManager()
        assert mgr.window_token_budget == 5555

    def test_shrink_window_makes_85pct_line_shrink(self, monkeypatch):
        """模型上下文调小 → 85% 触发线跟着降 (真实复现压缩的入口)"""
        monkeypatch.setenv("XIAOLEI_WINDOW_TOKEN_BUDGET", "2000")
        mgr = ContextBudgetManager()
        assert mgr.window_token_budget == 2000
        threshold = mgr.window_token_budget * mgr.compact_trigger_ratio
        assert threshold == 1700.0


class TestRepoConfigContract:
    def test_repo_config_has_window_keys(self):
        raw = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        llm = raw.get("llm") or {}
        assert "window_token_budget" in llm, \
            "config/app_config.json llm 段应含 window_token_budget"
        assert "model_context_windows" in llm, \
            "config/app_config.json llm 段应含 model_context_windows (dict)"
