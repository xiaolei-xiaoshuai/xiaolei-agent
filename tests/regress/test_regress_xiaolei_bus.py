# tests/regress/test_regress_xiaolei_bus.py
"""回归守卫（2026-12-06 P0）：网页端统一接入 ~/.xiaolei。

锁死：
1. 所有路径走 core.paths.state_dir()（XIAOLEI_STATE_DIR hermetic 可覆盖）；
2. 模型选择 POST 同 CLI 两处写入（model_selection.json + app_config.json）；
3. env-keys 只回键名不回值；domain/file 白名单 + 防穿越 + 截断。
"""
import json

import pytest

from api.routes import xiaolei


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(xiaolei, "_root", lambda: tmp_path)
    return tmp_path


def test_overview_lists_all_domains(isolated):
    (isolated / "profiles").mkdir()
    (isolated / "profiles" / "default_user.json").write_text("{}", encoding="utf-8")
    (isolated / "todos").mkdir()
    (isolated / "todos" / "a.json").write_text("[]", encoding="utf-8")
    ov = xiaolei.overview()
    assert "root" in ov and str(isolated) in ov["root"]
    assert ov["dirs"]["profiles"]["count"] == 1
    assert ov["dirs"]["todos"]["count"] == 1
    assert ov["files"]["model_selection.json"]["exists"] is False


def test_model_selection_writes_both_files(isolated, monkeypatch):
    """模型选择必须同时写 model_selection.json + app_config.json（CLI 同口径）。"""
    import core.engine.model_store as ms

    app_cfg = isolated / "app_config.json"
    monkeypatch.setattr(ms, "selection_path", lambda: isolated / "model_selection.json")
    monkeypatch.setattr(
        "cli.model_picker.APP_CONFIG_PATH", app_cfg, raising=False
    )

    out = xiaolei.set_model_selection(xiaolei.ModelSelectionReq(
        model="deepseek-chat", provider="deepseek",
    ))
    assert out["model"] == "deepseek-chat" and out["provider"] == "deepseek"
    sel = json.loads((isolated / "model_selection.json").read_text(encoding="utf-8"))
    assert sel["model"] == "deepseek-chat"
    cfg = json.loads(app_cfg.read_text(encoding="utf-8"))
    assert cfg["llm"]["default_model"] == "deepseek-chat"


def test_profiles_facts_write(isolated):
    out = xiaolei.add_fact("default_user", xiaolei.FactReq(content="测试事实", category="fact"))
    assert out["ok"] and out["facts"] == 1
    data = json.loads((isolated / "profiles" / "default_user.json").read_text(encoding="utf-8"))
    assert data["facts"][0]["content"] == "测试事实"
    assert xiaolei.list_profiles()["total"] == 1
    assert xiaolei.get_profile("default_user")["facts"][0]["category"] == "fact"


def test_domain_whitelist_and_no_traversal(isolated):
    with pytest.raises(Exception):
        xiaolei.list_domain("../../etc")
    (isolated / "todos").mkdir()
    (isolated / "todos" / "a.json").write_text("[]", encoding="utf-8")
    rows = xiaolei.list_domain("todos")
    assert rows["total"] == 1 and rows["items"][0]["name"] == "a.json"
    with pytest.raises(Exception):
        xiaolei.read_file("todos", "../model_selection.json")


def test_env_keys_only_names(isolated):
    (isolated / ".env").write_text("# comment\nDEEPSEEK_API_KEY=secret123\nMODEL=agnes\n", encoding="utf-8")
    out = xiaolei.env_keys()
    assert "DEEPSEEK_API_KEY" in out["keys"] and "MODEL" in out["keys"]
    assert "secret123" not in json.dumps(out)
