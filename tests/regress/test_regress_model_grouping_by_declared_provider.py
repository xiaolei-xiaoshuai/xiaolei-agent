"""回归: 模型面板按「哪个提供商声明了模型」分组, 而非请求路由的 fallback_default 兜底.

根因 (2026-11-30): cli/pt_app.py build_model_groups() 的 _prov() 以 pp.route(m)
作为模型 -> 提供商的分组依据。route() 是请求路由, 其 fallback_default 兜底
会把任意未命中模型都送到首个可用默认提供商 (如 Qwen), 导致 deepseek-coder /
glm-4 / auto / fusion 等非 Qwen 模型全被误归入 Qwen 组; 原有「斜杠模型归
第一个 model_passthrough 档案」分支同样会把任意 slug 模型误归。

修法: _prov() 改为按 default_model / fallback_models / 别名精确声明,
或 model_keyword 子串匹配来分组, config llm.providers 作终极回退,
不再调用 pp.route()。
"""

import sys
from pathlib import Path
from unittest import mock

from core.engine.provider_base import ProviderProfile


def _prof(name: str, display: str, *, keyword: str = "", passthrough: bool = False,
          fb_default: bool = True, default_model: str = "",
          fallback_models=(), aliases=()) -> ProviderProfile:
    return ProviderProfile(
        name=name, display_name=display, model_keyword=keyword,
        model_passthrough=passthrough, fallback_default=fb_default,
        default_model=default_model, fallback_models=tuple(fallback_models),
        aliases=tuple(aliases),
    )


def test_models_group_by_declared_provider_not_route_fallback(monkeypatch):
    """qwen 是首个 fallback_default 档案却不声明任何模型:
    auto / fusion / claude-sonnet-4-5 / gpt-4o 实际由 freellmapi 的
    fallback_models 声明, 应归入 FreeLLMAPI 组, 不应出现 Qwen 组。"""
    profiles = [
        _prof("qwen", "Qwen", fb_default=True),  # 声明不含任何模型
        _prof("freellmapi", "FreeLLMAPI", keyword="", passthrough=True, fb_default=True,
              default_model="auto",
              fallback_models=("auto", "fusion", "claude-sonnet-4-5", "gpt-4o")),
    ]
    monkeypatch.setattr(
        "core.engine.provider_profiles.list_profiles", lambda: profiles)
    monkeypatch.setattr("cli.model_picker.APP_CONFIG_PATH",
                        Path("/nonexistent/app_config.json"))
    # pt_app 在 import 时按 APP_CONFIG_PATH 构建 _config_prov_map；摘掉已缓存模块，
    # 确保本测试用空 config 重新 import，不受真实 config / 其它测试污染。
    sys.modules.pop("cli.pt_app", None)
    models = ["auto", "fusion", "claude-sonnet-4-5", "gpt-4o", "deepseek-coder"]
    with mock.patch("cli.model_picker._load_models",
                    return_value=(models, "", "")):
        from cli.pt_app import build_model_groups
        groups = build_model_groups()
    by_title = {g["title"]: g for g in groups}
    assert "Qwen" not in by_title, (
        f"Qwen 不声明任何模型, 不应出现 Qwen 分组: {list(by_title)}")
    assert set(by_title["FreeLLMAPI"]["items"]) == {
        "auto", "fusion", "claude-sonnet-4-5", "gpt-4o"}
    assert "deepseek-coder" in set(by_title.get("其他", {}).get("items", [])), (
        f"无人声明的模型应归入'其他', 实际: {list(by_title)}")


def test_exact_declaration_wins_over_route_fallback(monkeypatch):
    """deepseek-coder 由 deepseek 档案的 fallback_models 声明, 即使 route()
    会因 fallback_default 兜底到 qwen, 分组也必须是 DeepSeek。"""
    profiles = [
        _prof("qwen", "Qwen", fb_default=True),
        _prof("deepseek", "DeepSeek", keyword="deepseek", fb_default=False,
              fallback_models=("deepseek-chat", "deepseek-v4-flash", "deepseek-coder")),
    ]
    monkeypatch.setattr(
        "core.engine.provider_profiles.list_profiles", lambda: profiles)
    monkeypatch.setattr("cli.model_picker.APP_CONFIG_PATH",
                        Path("/nonexistent/app_config.json"))
    # pt_app 在 import 时按 APP_CONFIG_PATH 构建 _config_prov_map；摘掉已缓存模块，
    # 确保本测试用空 config 重新 import，不受真实 config / 其它测试污染。
    sys.modules.pop("cli.pt_app", None)
    with mock.patch("cli.model_picker._load_models",
                    return_value=(["deepseek-coder", "auto"], "", "")):
        from cli.pt_app import build_model_groups
        groups = build_model_groups()
    by_title = {g["title"]: g for g in groups}
    assert set(by_title["DeepSeek"]["items"]) == {"deepseek-coder"}
    assert "auto" in set(by_title.get("其他", {}).get("items", []))


def test_keyword_and_alias_grouping(monkeypatch):
    """model_keyword 子串匹配 + 别名精确匹配应各自归入对应提供商组。"""
    profiles = [
        _prof("qwen", "Qwen", fb_default=True),
        _prof("glm", "GLM", keyword="glm", fb_default=False,
              fallback_models=("glm-4-flash",)),
        _prof("claude", "Claude", aliases=("sonnet", "opus"), fb_default=False),
    ]
    monkeypatch.setattr(
        "core.engine.provider_profiles.list_profiles", lambda: profiles)
    monkeypatch.setattr("cli.model_picker.APP_CONFIG_PATH",
                        Path("/nonexistent/app_config.json"))
    # pt_app 在 import 时按 APP_CONFIG_PATH 构建 _config_prov_map；摘掉已缓存模块，
    # 确保本测试用空 config 重新 import，不受真实 config / 其它测试污染。
    sys.modules.pop("cli.pt_app", None)
    with mock.patch("cli.model_picker._load_models",
                    return_value=(["glm-4-plus", "opus", "deepseek-chat"], "", "")):
        from cli.pt_app import build_model_groups
        groups = build_model_groups()
    by_title = {g["title"]: g for g in groups}
    assert "glm-4-plus" in set(by_title["GLM"]["items"])
    assert "opus" in set(by_title["Claude"]["items"])
    assert "deepseek-chat" in set(by_title.get("其他", {}).get("items", []))
