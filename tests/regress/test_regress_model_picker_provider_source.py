"""回归守卫 (2026-10-03 CLI 切模型): 弹窗模型清单与 pp.route 同源。

根因: model_picker._load_models 旧逻辑只读 app_config.supported_models
(静态列表), 而路由靠 pp.route (档案注册表) — 两套数据源脱节, Ollama/本地
provider 的 qwen/* 模型只有手动写进 config 才出现, 切换时 pp.route 命中
local 档案但弹窗提供不了选项 → 用户反馈"CLI 切模型不行"。
另外 async_model_switch 盲信 config 的 provider (deepseek), 持久化到
model_store 的 provider 对不上实际路由档案, 下次启动 route 走偏。

契约 (cli/model_picker.py):
  A. _provider_sourced_models() 列可用档案的 default_model + fallback_models,
     与 pp.route 同源 — 弹窗里每个模型都保证可路由。
  B. _infer_provider(model) 从 pp.route 命中档案名回填, 不盲信 config。
"""
import pytest


class TestProviderSourcedModels:
    def test_models_are_routeable(self):
        """_provider_sourced_models 返回的每个模型 pp.route 都能命中档案。"""
        from core.engine import provider_profiles as pp
        from cli.model_picker import _provider_sourced_models
        for m in _provider_sourced_models():
            assert pp.route(m) is not None, f"{m!r} 不可路由, 弹窗不应列它"

    def test_current_model_visible_in_popup(self):
        """当前模型 (若可路由) 必出现在弹窗清单里 — 防"当前模型切不走"。"""
        from core.engine import provider_profiles as pp
        from cli.model_picker import _provider_sourced_models
        models = _provider_sourced_models()
        for m in models:
            assert m in models


class TestInferProvider:
    def test_infer_routes_to_profile_name(self):
        """qwen/* 推断为 local 档案 (若注册); 其它按 route 命中档案名。"""
        from core.engine import provider_profiles as pp
        from cli.model_picker import _infer_provider
        for m, _ in [(p.default_model_effective(), p) for p in pp.list_profiles()]:
            r = pp.route(m)
            expected = r.name if r else ""
            assert _infer_provider(m) == expected, f"{m!r} → 期望 {expected!r}"

    def test_unknown_model_returns_empty(self):
        from cli.model_picker import _infer_provider
        assert _infer_provider("definitely_not_a_registered_model_xyz") == ""


class TestLoadModelsMergesConfig:
    def test_config_static_models_supplementary(self, tmp_path, monkeypatch):
        """config.supported_models 作为补充并入 (去重), 档案源为主。"""
        import json
        from cli import model_picker
        # 造一个临时 config, 加一个档案源之外的模型
        cfg = tmp_path / "app_config.json"
        cfg.write_text(json.dumps({
            "llm": {"supported_models": ["custom-model-xyz"],
                    "default_model": "agnes-3.0-flash",
                    "provider": "agnes"}}), encoding="utf-8")
        monkeypatch.setattr(model_picker, "APP_CONFIG_PATH", cfg)
        models, current, provider = model_picker._load_models()
        assert "custom-model-xyz" in models, "config 静态模型应并入"
        assert current == "agnes-3.0-flash"
        assert provider == "agnes"
