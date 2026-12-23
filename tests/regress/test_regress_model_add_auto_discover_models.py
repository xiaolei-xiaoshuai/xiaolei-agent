"""回归守卫 — 添加提供商时自动从 /models 发现模型列表 (2026-12-21)

覆盖:
  1. _fetch_available_models 调用 fetch_models 并返回模型列表
  2. _fetch_available_models 失败返回空列表 (不崩)
  3. _launch_add_provider 使用从 /models 发现的模型作为 default_model
  4. 未发现模型时回退手动输入 default_model
"""
import json
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest


def test_fetch_available_models_returns_discovered(tmp_path: Path):
    """_fetch_available_models 调用 fetch_models 并返回模型列表。"""
    import cli.model_picker as mp

    fake_models = ["qwen-3-flash", "qwen-3-max", "qwen-2.5-coder"]
    with patch("core.engine.provider_base.ProviderProfile") as mock_prof:
        mock_instance = MagicMock()
        mock_instance.fetch_models.return_value = fake_models
        mock_prof.return_value = mock_instance

        result = mp._fetch_available_models(
            "https://api.example.com/v1", "", "MY_KEY", "sk-abc123"
        )
        assert result == fake_models
        mock_instance.fetch_models.assert_called_once_with(
            api_key="sk-abc123", timeout=8.0
        )


def test_fetch_available_models_failure_returns_empty(tmp_path: Path):
    """_fetch_available_models 失败返回空列表 (不崩)。"""
    import cli.model_picker as mp

    with patch("core.engine.provider_base.ProviderProfile") as mock_prof:
        mock_instance = MagicMock()
        mock_instance.fetch_models.side_effect = Exception("network error")
        mock_prof.return_value = mock_instance

        result = mp._fetch_available_models(
            "https://api.example.com/v1", "", "MY_KEY", "sk-abc123"
        )
        assert result == []


def test_launch_add_provider_uses_discovered_model(tmp_path: Path):
    """_launch_add_provider 使用从 /models 发现的模型作为 default_model。"""
    import cli.model_picker as mp
    from unittest.mock import patch as _patch

    discovered = ["qwen-3-flash", "qwen-3-max"]
    inputs = iter([
        "qwen-prod",                       # 提供商名
        "https://api.example.com/v1",      # base_url
        "MY_QWEN_KEY",                     # env 变量
        "",                                # /models 端点地址 (跳过)
        "sk-fake-key",                     # API Key 实际值
        "1",                               # 选择发现的第 1 个模型
        "",                                # 备选模型 fallback (跳过)
        "qwen",                            # 路由关键字 model_keyword
        "n",                               # 透传网关 model_passthrough
        "",                                # context_windows (跳过)
    ])
    with _patch("builtins.input", side_effect=lambda _: next(inputs)), \
         _patch("os.getenv", return_value=""), \
         _patch("cli.model_picker._fetch_available_models", return_value=discovered), \
         _patch("cli.provider_add.generate_provider_model_data") as mock_gen:
        mock_gen.return_value = {"path": str(tmp_path / "models" / "qwen-prod.json"),
                                 "name": "qwen-prod", "message": "ok"}
        mp._launch_add_provider()
    # generate_provider_model_data 应收到发现的 default_model
    call_args = mock_gen.call_args
    # name 是位置参数 (call_args.args[0]), default_model 是关键字参数 (call_args.kwargs)
    assert call_args.args[0] == "qwen-prod"
    assert call_args.kwargs["default_model"] == "qwen-3-flash"


def test_launch_add_provider_fallback_to_manual_when_none_discovered(tmp_path: Path):
    """未发现模型时回退手动输入 default_model。"""
    import cli.model_picker as mp
    from unittest.mock import patch as _patch

    inputs = iter([
        "qwen-fallback",                   # 提供商名
        "https://api.example.com/v1",      # base_url
        "MY_QWEN_KEY",                     # env 变量
        "",                                # /models 端点地址 (跳过)
        "sk-fake-key",                     # API Key 实际值
        "",                                # 未发现模型 → 手动输入 default_model
        "",                                # 备选模型 (跳过)
        "qwen",                            # 路由关键字 model_keyword
        "n",                               # 透传网关 model_passthrough
        "",                                # context_windows (跳过)
    ])
    with _patch("builtins.input", side_effect=lambda _: next(inputs)), \
         _patch("os.getenv", return_value=""), \
         _patch("cli.model_picker._fetch_available_models", return_value=[]), \
         _patch("cli.provider_add.generate_provider_model_data") as mock_gen:
        mock_gen.return_value = {"path": str(tmp_path / "models" / "qwen-fallback.json"),
                                 "name": "qwen-fallback", "message": "ok"}
        mp._launch_add_provider()
    call_args = mock_gen.call_args
    assert call_args.args[0] == "qwen-fallback"
    assert call_args.kwargs["default_model"] == ""
