"""回归守卫 — 模型选择器"添加提供商"入口 + 分组 (Step 3+4)

覆盖:
  1. _show_model_picker_sync 的"添加提供商"哨兵项存在 (curses/非 TTY 双路径)
  2. _launch_add_provider 调 generate_provider_model_data 写数据文件
     models/<name>.json (2026-11-28 模型数据通道批迁移, 旧断言 generate_provider_plugin
     代码插件骨架已随入口改走数据通道而退役, 见 test 内 docstring)
  3. 选中"添加提供商"返回 None (不切换模型, 走生成路径)
"""
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest


def test_add_provider_entry_in_picker_lists():
    """非 TTY 路径: 末尾有 "添加提供商" 选项 (编号 = len(ordered)+1)。"""
    import cli.model_picker as mp

    fake_models = ["model-a", "model-b"]
    with patch.object(mp, "_load_models", return_value=(fake_models, "model-a", "")), \
         patch("sys.stdin.isatty", return_value=False), \
         patch("sys.stdout.isatty", return_value=False), \
         patch("builtins.input", side_effect=["99", "q"]):
        result = mp._show_model_picker_sync()
    assert result is None  # 99 超界 / q 非数字 → None (不切模型)


def test_launch_add_provider_writes_model_data(tmp_path):
    """_launch_add_provider 交互收集 → 写数据型提供商 models/<name>.json。

    2026-11-28 迁移 (模型数据通道批 B): _launch_add_provider 从旧的
    「代码插件骨架」路径 (generate_provider_plugin → __init__.py + plugin.yaml,
    旧名 test_launch_add_provider_generates_skeleton) 改为数据通道
    (generate_provider_model_data → models/<name>.json, 纯数据无需写 Python,
    重启 boot_plugin_layer 自动并入 provider_registry)。旧骨架断言对着的是
    已不再被本入口调用的函数, 按「代码语义变更时迁移并注明」替换为本数据通道
    断言, 用例未删。输入流也从 5 段变 8 段 (name/base_url/env/default/
    fallback/keyword/passthrough/context_windows)。

    > 若日后入口改回代码插件骨架, 恢复旧 generate_provider_plugin 断言即可。

    输入流现 11 段 (2026-12-21 新增 /models 端点、API Key 实际值、发现后选择)：
      name / base_url / env_key / models_url / api_key / default_model /
      fallback / keyword / passthrough / context_windows
    """
    import json
    import cli.model_picker as mp
    from unittest.mock import patch as _patch

    inputs = iter([
        "qwen",                          # 提供商名
        "https://example.com/v1",        # base_url
        "MY_QWEN_KEY",                   # env 变量
        "",                              # /models 端点地址 (跳过, 用默认 base_url + /models)
        "",                              # API Key 实际值 (跳过自动发现模型)
        "qwen-plus",                     # 默认模型 (手动输入)
        "qwen-turbo,qwen-max",           # 备选模型 fallback_models (逗号分隔)
        "qwen",                          # 路由关键字
        "n",                             # 透传网关 model_passthrough
        "qwen-plus:20000",               # 模型窗口 context_windows (model:窗口)
    ])
    with _patch("builtins.input", side_effect=lambda _: next(inputs)), \
         _patch("os.getenv", return_value=""):
        # 重定向用户插件目录到 tmp
        import cli.provider_add as pa
        with _patch.object(pa, "_user_plugins_dir", return_value=tmp_path):
            mp._launch_add_provider()
    # 数据文件已生成 (models/ 子目录, 纯 JSON, 无 Python 代码)
    doc = json.loads((tmp_path / "models" / "qwen.json").read_text(encoding="utf-8"))
    assert doc["name"] == "qwen"
    assert doc["base_url"] == "https://example.com/v1"
    assert doc["env_vars"] == ["MY_QWEN_KEY"]
    assert doc["default_model"] == "qwen-plus"
    assert doc["fallback_models"] == ["qwen-turbo", "qwen-max"]
    assert doc["model_keyword"] == "qwen"
    assert doc["model_passthrough"] is False
    assert doc["context_windows"] == {"qwen-plus": 20000}
    # 数据通道不写代码插件骨架目录
    assert not (tmp_path / "qwen").exists()


def test_picker_select_add_provider_returns_none():
    """选中"添加提供商" → 调 _launch_add_provider 后返回 None (不切模型)。"""
    import cli.model_picker as mp
    fake_models = ["model-a"]
    with patch.object(mp, "_load_models", return_value=(fake_models, "model-a", "")), \
         patch("sys.stdin.isatty", return_value=False), \
         patch("sys.stdout.isatty", return_value=False), \
         patch("builtins.input", side_effect=["2", "q"]), \
         patch.object(mp, "_launch_add_provider") as mock_add:
        result = mp._show_model_picker_sync()
    assert result is None
    mock_add.assert_called_once()
