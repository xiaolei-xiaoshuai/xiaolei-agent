"""回归守卫: 数据型提供商目录 ~/.xiaolei/plugins/models/ (2026-11-28).

## 现场 / 动机

"预填提供商" 原来是代码插件 (`__init__.py` 调 register_llm_provider), 加个新
提供商要手写 Python; 窗口还写死在仓库 model_windows.py。用户拍板: 把模型单独
放到 `~/.xiaolei/plugins/models/` 数据目录, 放 JSON 就行, 不用写代码。

## 契约 (本文件锁死)

1. 目录不存在 / 空 → 0 档案, 不抛;
2. 坏 JSON / 缺 name → 跳过 + 不崩, 其余合法文件照常;
3. 合法 JSON → 构造 ProviderProfile, bridge 进 provider_registry (同名拒绝);
4. context_windows 随档案挂上 → model_windows 查不到家族时按档案推窗口;
5. CLI generate_provider_model_data 写 JSON, 重启即见 (数据通道, 不生成 Python)。
"""
import json
import os

import pytest


@pytest.fixture(autouse=True)
def _state_dir_env(tmp_path, monkeypatch):
    state = tmp_path / "state"
    models = state / "plugins" / "models"
    models.mkdir(parents=True)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(state))
    monkeypatch.setenv("XIAOLEI_LEGACY_DATA_DIR", str(state))
    yield models


@pytest.fixture(autouse=True)
def _reset_registry():
    """provider_registry 是模块级单例, 跨用例清空, 防污染。

    teardown 必须恢复内置档案，否则后续测试文件
    (如 test_regress_plugin_llm_bridge) 依赖的内置 openrouter/agnes 档案
    会被清掉 → 跨文件测试污染。

    内置档案由 provider_registry 模块 import 时的 _discover_builtin_providers()
    同步调 _bridge_bundled_llm_profiles() 注册；teardown 直接调它恢复，
    不走 async 的 boot_plugin_layer (会报 coroutine never awaited)。
    """
    from core.engine import provider_registry as pr
    pr._registry.clear()
    yield
    pr._registry.clear()
    # 恢复内置档案: _bridge_bundled_llm_profiles 有幂等标记 _bundled_bridge_done,
    # import 期首次调用已把它置 True，再调直接 return。teardown 先重置标记再调。
    try:
        import core.plugin_registry as _plreg
        _plreg._bundled_bridge_done = False
        _plreg._bridge_bundled_llm_profiles()
    except Exception:
        pass


def _write_model(models_dir, name, **extra):
    doc = {"name": name, "env_vars": [f"{name.upper()}_KEY"], "fallback_default": True}
    doc.update(extra)
    p = models_dir / f"{name}.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


class TestLoadAndBridge:
    def test_missing_dir_returns_empty(self, _state_dir_env):
        from core.engine import model_data_registry as mdr
        assert mdr.load_model_data_providers() == []
        assert mdr.bridge_model_data_providers() == []

    def test_legal_json_bridged_and_routable(self, _state_dir_env):
        _write_model(_state_dir_env, "myprov",
                     base_url="http://127.0.0.1:9999/v1",
                     default_model="my-model-a",
                     fallback_models=["my-model-b"])
        from core.engine import model_data_registry as mdr
        from core.engine import provider_registry as pr
        bridged = mdr.bridge_model_data_providers()
        assert "myprov" in bridged
        prof = pr.get_profile("myprov")
        assert prof is not None
        assert prof.default_model == "my-model-a"
        assert "my-model-b" in prof.fallback_models

    def test_bad_json_skipped_not_crash(self, _state_dir_env):
        (_state_dir_env / "broken.json").write_text(
            "{ this is not json", encoding="utf-8")
        _write_model(_state_dir_env, "goodone", default_model="gm")
        from core.engine import model_data_registry as mdr
        docs = mdr.load_model_data_providers()
        names = [d["name"] for d in docs]
        assert "goodone" in names
        assert "broken" not in names

    def test_duplicate_name_refused(self, _state_dir_env, monkeypatch):
        _write_model(_state_dir_env, "dup")
        from core.engine import model_data_registry as mdr
        from core.engine import provider_registry as pr
        assert mdr.bridge_model_data_providers() == ["dup"]
        # 再桥一次 (档案已在注册表) → 全拒绝
        assert mdr.bridge_model_data_providers() == []
        # 代码插件同名 → 数据通道让位 (P0-2)
        assert pr.get_profile("dup") is not None


class TestContextWindowsExtension:
    def test_context_windows_hangs_off_profile(self, _state_dir_env):
        _write_model(_state_dir_env, "winprov",
                     default_model="auto",
                     fallback_models=["auto"],
                     context_windows={"auto": 160_000, "fusion": 128_000})
        from core.engine import model_data_registry as mdr
        mdr.bridge_model_data_providers()
        from core.engine import provider_registry as pr
        prof = pr.get_profile("winprov")
        assert prof.context_windows == {"auto": 160_000, "fusion": 128_000}

    def test_window_kb_falls_back_to_profile_context_windows(self, _state_dir_env, monkeypatch):
        """家族 KB 查不到 'auto' → 按档案 context_windows 推窗口, 不再掉 12000。"""
        _write_model(_state_dir_env, "winprov",
                     env_vars=["WINPROV_KEY"],
                     default_model="auto",
                     fallback_models=["auto"],
                     context_windows={"auto": 160_000})
        from core.engine import model_data_registry as mdr
        monkeypatch.setenv("WINPROV_KEY", "test-key")
        mdr.bridge_model_data_providers()
        from core.engine.model_windows import lookup_model_window
        # 家族 KB 不认 "auto" → 走档案 context_windows
        hit = lookup_model_window("auto")
        assert hit is not None, "auto 应按档案 context_windows 推窗口"
        tokens, label = hit
        assert "winprov" in label
        assert tokens == min(int(160_000 * 0.8), 400_000)

    def test_known_family_still_wins_over_profile(self, _state_dir_env):
        """已知家族 (agnes-3.0-flash) 仍走家族 KB, 不被档案 context_windows 干扰。"""
        _write_model(_state_dir_env, "winprov",
                     context_windows={"agnes-3.0-flash": 12345})
        from core.engine import model_data_registry as mdr
        mdr.bridge_model_data_providers()
        from core.engine.model_windows import lookup_model_window
        hit = lookup_model_window("agnes-3.0-flash")
        assert hit is not None
        assert hit[1] == "agnes-3.x", "已知家族必须走家族 KB, 不能走档案覆盖"


class TestCliDataGenerator:
    def test_generate_writes_json_not_python(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_USER_PLUGINS_DIR", str(tmp_path / "plugins"))
        from cli.provider_add import generate_provider_model_data
        out = generate_provider_model_data(
            "testprov", base_url="http://127.0.0.1:1/v1",
            default_model="m1", fallback_models="m2,m3",
            context_windows={"m1": 100_000},
        )
        target = tmp_path / "plugins" / "models" / "testprov.json"
        assert target.exists()
        doc = json.loads(target.read_text(encoding="utf-8"))
        assert doc["fallback_models"] == ["m2", "m3"]
        assert doc["context_windows"] == {"m1": 100_000}
        # 数据通道: 没生成 __init__.py (对比旧代码插件骨架)
        assert not (tmp_path / "plugins" / "testprov").exists()
