"""回归守卫: 插件 register_llm_provider 档案桥接进引擎 provider_registry.

根因 (2026-09-23 插件审计): register_llm_provider 注册进
PluginManager._llm_profiles 后全仓无消费者 — 6 个可插拔面实际通电 4.5
(llm 面声明了但没接电; provider 插件化走了 core/engine/providers/ 的
pkgutil 通道, 绕开插件面)。

修复: boot_plugin_layer 激活后 _bridge_llm_profiles() 把 LLMProviderProfile
映射成 ProviderProfile 注册进 core.engine.provider_registry;
与已有档案 (内置/先注册插件) 同名 → 拒绝覆盖 (对齐 P0-2 工具面内置保护)。
model_keyword 留空 → 不劫持模型名关键字路由, 仅显式 provider 配置可达。

守卫目标:
  1. boot 后插件注册的独名 provider 在 provider_registry 可见;
     其 env 未设 → available() 为 False, 不进 available_profiles/route。
  2. 与内置 provider (openrouter) 同名 → 拒绝覆盖, 内置档案对象不变。
  3. 插件 provider env 已设 → 进 available_profiles 且 route 兜底可达
     (排在内置之后, 内置不可用时才兜底 — 不抢占)。
"""
import os
from pathlib import Path

import pytest

import core.plugin_registry as pr
from core.engine import provider_registry as ppr


def _mk_llm_plugin(base: Path, dir_name: str, provider_name: str, env: str) -> None:
    d = base / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {dir_name}\nversion: 1.0.0\ndescription: llm bridge probe\n"
        "pip_dependencies: []\nhooks: []\n", encoding="utf-8")
    (d / "__init__.py").write_text(f'''
def register(ctx):
    ctx.register_llm_provider(
        name="{provider_name}",
        base_url="http://hermetic.local",
        env_vars=("{env}",),
        description="regress probe",
    )
''', encoding="utf-8")


def _isolate_plugin_dirs(monkeypatch, tmp_path, user: list):
    """user: [(dir_name, provider_name, env_key)] — env key 由调用方显式给, 不靠索引拼"""
    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", tmp_path / "bundled")
    (tmp_path / "bundled").mkdir(parents=True, exist_ok=True)
    user_dir = tmp_path / "user"
    user_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", user_dir)
    for dir_name, provider_name, env_key in user:
        _mk_llm_plugin(user_dir, dir_name, provider_name, env_key)
    from core.plugin_registry import reset_plugin_manager
    reset_plugin_manager()
    return user_dir


@pytest.mark.asyncio
async def test_plugin_llm_profile_bridged_and_gated(monkeypatch, tmp_path):
    """独名 provider 桥接成功; env 未设 → 不可用, 不污染路由"""
    _isolate_plugin_dirs(monkeypatch, tmp_path, [("llm_probe_a", "regress-hermetic-llm-a", "REGRESS_HLM_A_KEY")])

    out = await pr.boot_plugin_layer()
    assert "regress-hermetic-llm-a" in out.get("llm_profiles", []), (
        f"boot 未桥接插件 LLM 档案: llm_profiles={out.get('llm_profiles')}")
    prof = ppr.get_profile("regress-hermetic-llm-a")
    assert prof is not None
    assert prof.base_url == "http://hermetic.local"

    monkeypatch.delenv("REGRESS_HLM_A_KEY", raising=False)
    assert prof.available() is False
    assert "regress-hermetic-llm-a" not in [p.name for p in ppr.available_profiles()]


@pytest.mark.asyncio
async def test_builtin_name_conflict_refused(monkeypatch, tmp_path):
    """与内置 openrouter 同名 → 拒绝覆盖, 内置档案对象不被换掉"""
    _isolate_plugin_dirs(monkeypatch, tmp_path, [("llm_probe_b", "openrouter", "REGRESS_HLM_B_KEY")])

    before = ppr.get_profile("openrouter")
    assert before is not None, "前置: 内置 openrouter 档案应已发现"

    out = await pr.boot_plugin_layer()
    assert "openrouter" not in out.get("llm_profiles", []), "内置同名应被拒绝"
    assert ppr.get_profile("openrouter") is before, "内置档案对象不应被覆盖"


@pytest.mark.asyncio
async def test_available_plugin_provider_reaches_fallback(monkeypatch, tmp_path):
    """env 已设 → 可用; 内置全不可用时 route 兜底可达 (排在内置之后不抢占)"""
    _isolate_plugin_dirs(monkeypatch, tmp_path, [("llm_probe_c", "regress-hermetic-llm-b", "REGRESS_HLM_C_KEY")])
    key = "REGRESS_HLM_C_KEY"
    monkeypatch.setenv(key, "sk-hermetic")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("AGNES_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("GLM_API_KEY", raising=False)

    out = await pr.boot_plugin_layer()
    assert "regress-hermetic-llm-b" in out.get("llm_profiles", [])

    avail = [p.name for p in ppr.available_profiles()]
    assert "regress-hermetic-llm-b" in avail
    # 内置全不可用 → 插件档案是唯一 fallback_default
    routed = ppr.route("")
    assert routed is not None and routed.name == "regress-hermetic-llm-b"


@pytest.mark.asyncio
async def test_widened_llm_fields_bridge_end_to_end(monkeypatch, tmp_path):
    """阶段 0: 加宽的 5 个纯知识字段 (model_keyword/model_passthrough/fallback_default/
    supports_vision/fallback_models) 经 _bridge_llm_profiles 透传进引擎 ProviderProfile,
    关键字路由即刻生效 (旧语义: 留空不劫持路由, 传了就走关键字命中)"""
    base = tmp_path / "user"
    base.mkdir(parents=True, exist_ok=True)
    d = base / "llm_probe_d"
    d.mkdir()
    (d / "plugin.yaml").write_text(
        "name: llm_probe_d\nversion: 1.0.0\ndescription: widened bridge probe\n"
        "pip_dependencies: []\nhooks: []\n", encoding="utf-8")
    (d / "__init__.py").write_text('''
def register(ctx):
    ctx.register_llm_provider(
        name="regress-hermetic-llm-d",
        base_url="http://hermetic.local",
        env_vars=("REGRESS_HLM_D_KEY",),
        model_keyword="regresshermd",
        model_passthrough=True,
        supports_vision=True,
        fallback_models=("rm-a", "rm-b"),
    )
''', encoding="utf-8")
    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", tmp_path / "bundled")
    (tmp_path / "bundled").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", base)
    from core.plugin_registry import reset_plugin_manager
    reset_plugin_manager()

    monkeypatch.setenv("REGRESS_HLM_D_KEY", "sk-hermetic")
    out = await pr.boot_plugin_layer()
    assert "regress-hermetic-llm-d" in out.get("llm_profiles", [])

    prof = ppr.get_profile("regress-hermetic-llm-d")
    assert prof is not None
    assert prof.model_keyword == "regresshermd"
    assert prof.model_passthrough is True
    assert prof.supports_vision is True
    assert prof.fallback_models == ("rm-a", "rm-b")
    assert prof.fallback_default is True   # 与 ProviderProfile 默认一致, 未被插件门改默

    # 关键字路由即刻命中 (旧门砍掉 model_keyword → 此断言必红)
    routed = ppr.route("regresshermd-x1")
    assert routed is not None and routed.name == "regress-hermetic-llm-d", (
        f"加宽后关键字路由应命中, 实际 route='regresshermd-x1' → {routed}")

