"""回归守卫: 项目级配置覆盖 (2026-12-20)

全局 config/app_config.json 为底，<cwd>/.xiaolei/config.json 深合并覆盖。

钉死：
  ① 无项目配置 → 与全局一致；有 → 只覆盖出现的键，其余继承
  ② 嵌套 dict 递归合并（llm.providers.<name> 逐键覆盖）
  ③ 门控 XIAOLEI_PROJECT_CONFIG=0 回滚旧行为
  ④ XIAOLEI_PROJECT_CONFIG_FILE 显式指定；坏 JSON 静默回退
  ⑤ 不写 os.environ（不污染子进程 / 第三方库）
  ⑥ 五个读点都统一走 core.project_config（不再各自 hardcode 路径）
"""
import json
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import project_config as pc


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("XIAOLEI_PROJECT_CONFIG", "XIAOLEI_PROJECT_CONFIG_FILE"):
        monkeypatch.delenv(k, raising=False)
    yield


@pytest.fixture
def global_cfg(tmp_path, monkeypatch):
    p = tmp_path / "app_config.json"
    p.write_text(json.dumps({
        "app_name": "global",
        "llm": {
            "default_model": "global-model",
            "rate_limit_rpm": 20,
            "providers": {
                "agnes": {"default": "a1", "models": ["a1", "a2"]},
                "deepseek": {"default": "d1"},
            },
        },
    }), encoding="utf-8")
    monkeypatch.setattr(pc, "_APP_CONFIG_PATH", p)
    return p


def _write_project(tmp_path, data):
    d = tmp_path / ".xiaolei"
    d.mkdir(exist_ok=True)
    (d / "config.json").write_text(json.dumps(data), encoding="utf-8")


class TestDeepMerge:
    def test_no_project_config_returns_global(self, tmp_path, global_cfg):
        out = pc.load_app_config(cwd=str(tmp_path))
        assert out["app_name"] == "global"
        assert out["llm"]["default_model"] == "global-model"

    def test_override_only_present_keys(self, tmp_path, global_cfg):
        _write_project(tmp_path, {"llm": {"default_model": "project-model"}})
        out = pc.load_app_config(cwd=str(tmp_path))
        assert out["llm"]["default_model"] == "project-model"
        assert out["llm"]["rate_limit_rpm"] == 20      # 未覆盖 → 继承
        assert out["app_name"] == "global"             # 未覆盖 → 继承

    def test_nested_provider_merge(self, tmp_path, global_cfg):
        _write_project(tmp_path, {"llm": {"providers": {
            "agnes": {"default": "project-agnes"},
        }}})
        out = pc.load_app_config(cwd=str(tmp_path))
        prov = out["llm"]["providers"]
        assert prov["agnes"]["default"] == "project-agnes"
        assert prov["agnes"]["models"] == ["a1", "a2"]   # 同 provider 内未覆盖键继承
        assert prov["deepseek"]["default"] == "d1"        # 其它 provider 完整保留

    def test_scalar_replaces_dict(self, tmp_path, global_cfg):
        _write_project(tmp_path, {"llm": "disabled"})
        out = pc.load_app_config(cwd=str(tmp_path))
        assert out["llm"] == "disabled"

    def test_switch_off(self, tmp_path, global_cfg, monkeypatch):
        _write_project(tmp_path, {"llm": {"default_model": "project-model"}})
        monkeypatch.setenv("XIAOLEI_PROJECT_CONFIG", "0")
        out = pc.load_app_config(cwd=str(tmp_path))
        assert out["llm"]["default_model"] == "global-model"

    def test_explicit_file_env(self, tmp_path, global_cfg, monkeypatch):
        other = tmp_path / "elsewhere.json"
        other.write_text(json.dumps({"llm": {"default_model": "env-model"}}), encoding="utf-8")
        monkeypatch.setenv("XIAOLEI_PROJECT_CONFIG_FILE", str(other))
        out = pc.load_app_config(cwd=str(tmp_path / "unrelated"))
        assert out["llm"]["default_model"] == "env-model"

    def test_bad_json_falls_back(self, tmp_path, global_cfg):
        _write_project(tmp_path, {})
        (tmp_path / ".xiaolei/config.json").write_text("{bad json", encoding="utf-8")
        out = pc.load_app_config(cwd=str(tmp_path))
        assert out["llm"]["default_model"] == "global-model"

    def test_missing_global_falls_back_to_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pc, "_APP_CONFIG_PATH", tmp_path / "no-such.json")
        assert pc.load_app_config(cwd=str(tmp_path)) == {}

    def test_no_env_pollution(self, tmp_path, global_cfg):
        before = dict(os.environ)
        _write_project(tmp_path, {"llm": {"default_model": "project-model"}})
        pc.load_app_config(cwd=str(tmp_path))
        assert dict(os.environ) == before


class TestAccessors:
    def test_llm_shortcut(self, tmp_path, global_cfg):
        _write_project(tmp_path, {"llm": {"rate_limit_rpm": 7}})
        llm = pc.load_app_config_llm(cwd=str(tmp_path))
        assert llm["rate_limit_rpm"] == 7
        assert llm["default_model"] == "global-model"

    def test_get_config_value(self, tmp_path, global_cfg):
        _write_project(tmp_path, {"llm": {"default_model": "project-model"}})
        assert pc.get_config_value("llm.default_model", cwd=str(tmp_path)) == "project-model"
        assert pc.get_config_value("llm.rate_limit_rpm", cwd=str(tmp_path)) == 20
        assert pc.get_config_value("no.such.key", default="fallback", cwd=str(tmp_path)) == "fallback"


class TestReadSitesUnified:
    @pytest.mark.parametrize("rel,needle", [
        ("core/engine/llm_backend.py", "from core.project_config import load_app_config_llm"),
        ("core/multi_agent_v2/agents/context_budget.py", "from core.project_config import load_app_config_llm"),
        ("cli/model_picker.py", "from core.project_config import load_app_config"),
        ("web_app/server.py", "from core.project_config import load_app_config"),
    ])
    def test_site_uses_single_source(self, rel, needle):
        src = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        assert needle in src, f"{rel} 应走 core.project_config 单一来源"

    def test_llm_backend_has_no_hardcoded_path(self):
        src = (PROJECT_ROOT / "core/engine/llm_backend.py").read_text(encoding="utf-8")
        assert 'parents[2] / "config" / "app_config.json"' not in src

    def test_context_budget_has_no_hardcoded_path(self):
        src = (PROJECT_ROOT / "core/multi_agent_v2/agents/context_budget.py").read_text(encoding="utf-8")
        assert '"config" / "app_config.json"' not in src
