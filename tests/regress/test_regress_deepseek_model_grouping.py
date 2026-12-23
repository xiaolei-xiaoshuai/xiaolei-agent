"""回归: DeepSeek 模型应按提供商分组显示（不被统称为"其他"）。

根因: DEEPSEEK_API_KEY 未配置时，DeepSeek 不在 available_profiles() 中，
pp.route() 返回 None，_prov() 返回 ""，deepseek-chat 被丢进"其他"组被统称。
修法:
  1. cli/model_picker.py _load_models(): 补充 config llm.providers[].models，
     让 deepseek-v4-flash / deepseek-coder 等出现在选项里。
  2. cli/pt_app.py build_model_groups() 的 _prov(): pp.route() 返回 None 时，
     回退到 pp.list_profiles() 的精确匹配 / 关键字匹配，把 deepseek-* 归到
     "DeepSeek" 组，即使提供商不可用。
"""
import os

import pytest


def _clear_deepseek_env(monkeypatch):
    """确保 DeepSeek 不可用，模拟 CI / 无 API Key 环境。"""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("AGNES_API_KEY", raising=False)


def test_deepseek_models_in_load_models(monkeypatch):
    """deepseek-chat / deepseek-v4-flash / deepseek-coder 都应出现在 _load_models 里。"""
    _clear_deepseek_env(monkeypatch)
    from cli.model_picker import _load_models
    models, _current, _prov = _load_models()
    for m in ("deepseek-chat", "deepseek-v4-flash", "deepseek-coder"):
        assert m in models, f"{m} 应出现在模型列表中，实际: {models}"


def test_deepseek_grouped_under_deepseek_header(monkeypatch):
    """build_model_groups() 应把 deepseek-* 模型归入 "DeepSeek" 组，而非"其他"。"""
    _clear_deepseek_env(monkeypatch)
    from cli.pt_app import build_model_groups
    groups = build_model_groups()
    by_title = {g["title"]: g for g in groups}
    # DeepSeek 组必须存在且包含 deepseek-chat（至少该模型一定存在）
    deepseek_group = by_title.get("DeepSeek")
    assert deepseek_group is not None, f"应有 DeepSeek 分组，实际组: {list(by_title)}"
    deepseek_items = set(deepseek_group["items"])
    assert "deepseek-chat" in deepseek_items, (
        f"deepseek-chat 应在 DeepSeek 组内，实际: {deepseek_items}"
    )
    # 如果 config 里的 deepseek-v4-flash / deepseek-coder 被加载，也应在 DeepSeek 组
    for m in ("deepseek-v4-flash", "deepseek-coder"):
        if m in set().union(*(set(g["items"]) for g in groups)):
            assert m in deepseek_items, f"{m} 应在 DeepSeek 组内，实际: {deepseek_items}"


def test_deepseek_not_in_other_group(monkeypatch):
    """deepseek-chat 不应被丢进"其他"组。"""
    _clear_deepseek_env(monkeypatch)
    from cli.pt_app import build_model_groups
    groups = build_model_groups()
    by_title = {g["title"]: g for g in groups}
    other = by_title.get("其他")
    if other:
        assert "deepseek-chat" not in set(other["items"]), (
            "deepseek-chat 不应被统称为'其他'"
        )
