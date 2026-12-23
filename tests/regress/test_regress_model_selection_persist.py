"""回归: 用户级模型选择持久化 (model_picker → ~/.xiaolei/model_selection.json → 运行时)。

根因 (2026-09-20 审计): 提供商插件化 (Hermes 式 registry/profiles) 落地后,
"当前用哪个提供商/模型" 的决策仍是遗留链路 — model_picker 只写仓库内
config/app_config.json, 而运行时 LLM 后端只认 MODEL 环境变量 (.env 注入) 或
内置 agnes fallback, 用户切模型对下一次运行完全不生效。
Hermes 等价物: ~/.hermes/auth.json 持有用户级模型/凭据选择, 运行时权威读取。

守卫: 1) 选择落用户目录 (XIAOLEI_STATE_DIR 可重定向); 2) 解析序 选择>env>fallback;
      3) picker 的 "当前模型" 与持久化一致; 4) 失败告警文案动态化 (不再谎报"已关闭 X, 仅 Agnes")。
"""
import importlib
import json
from pathlib import Path

import pytest


def _reload_backend(monkeypatch, tmp_state: str):
    monkeypatch.delenv("MODEL", raising=False)
    for f in (Path(tmp_state) / "model_selection.json").glob("*"):
        f.unlink()
    import core.engine.llm_backend as lb
    importlib.reload(lb)
    return lb


def test_env_fallback_when_no_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MODEL", "deepseek-chat")
    lb = _reload_backend(monkeypatch, str(tmp_path))
    assert lb.DEFAULT_MODEL == "deepseek-chat"


def test_selection_beats_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MODEL", "deepseek-chat")
    from core.engine.model_store import save_selection
    save_selection("glm-4-flash", "glm")
    lb = _reload_backend(monkeypatch, str(tmp_path))
    assert lb.DEFAULT_MODEL == "glm-4-flash"


def test_selection_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    from core.engine.model_store import save_selection, load_selection
    assert load_selection() == (None, "")
    p = save_selection("deepseek-chat", "deepseek")
    assert json.loads(p.read_text())["model"] == "deepseek-chat"
    assert load_selection() == ("deepseek-chat", "deepseek")
    # 损坏文件不炸, 返回空选择
    p.write_text("{broken", encoding="utf-8")
    assert load_selection() == (None, "")


def test_picker_current_prefers_user_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    from core.engine.model_store import save_selection
    save_selection("agnes-2.5-flash", "agnes")
    from cli.model_picker import _load_models
    _models, current, _prov = _load_models()
    assert current == "agnes-2.5-flash"
