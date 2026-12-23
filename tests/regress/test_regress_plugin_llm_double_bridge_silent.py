"""回归守卫: 插件 LLM 档案「自家重桥」静默, 真·内置冲突仍告警 (2026-11-08 启动 WARNING 墙).

根因: provider_registry import 期 _bridge_bundled_llm_profiles() (仓库 plugins/ 迁到
~/.xiaolei/plugins/ 后 ponytail 回退激活 user 通道 4 厂商) 与 boot_plugin_layer 末尾
_bridge_llm_profiles() 会**各桥一次同一批档案**。重桥命中已注册的同名档案时, 旧实现一律
打 WARNING「插件 LLM 提供商 X 与已有档案同名, 已拒绝覆盖」→ 启动屏 7 行同型红 WARNING
把幂等 no-op 渲染成吓人的一堵墙。

修复 (core/plugin_registry.py::_bridge_llm_profiles): 桥接注册的 ProviderProfile 打
`_bridged_from_plugin=True` 标记 (随对象走, 无模块级全局态); 冲突分支看 registry 里现对象
是否带标记 —— 带标记 = 自家重桥, 静默 (DEBUG); 不带 = 真·内置冲突, 保留 WARNING (P0-2 语义)。

守卫目标 (TDD 先红后绿):
  1. 同一插件档案桥两次 (模拟 import 期 + boot 期) → 第二次**不再**打「已拒绝覆盖」WARNING,
     且档案仍解析得到、对象带标记。
  2. 负面控制: 插件档案撞上**引擎内置** (未打标) 档案 → 仍打 WARNING + 拒绝覆盖 (不被误杀)。
"""
import logging
from pathlib import Path

import pytest

import core.plugin_registry as pr
from core.engine import provider_registry as ppr


def _mk_llm_plugin(base: Path, dir_name: str, provider_name: str, env: str) -> None:
    d = base / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {dir_name}\nversion: 1.0.0\ndescription: dbl-bridge probe\n"
        "pip_dependencies: []\nhooks: []\n", encoding="utf-8")
    (d / "__init__.py").write_text(f'''
def register(ctx):
    ctx.register_llm_provider(
        name="{provider_name}",
        base_url="http://hermetic.local",
        env_vars=("{env}",),
        description="regress dbl probe",
    )
''', encoding="utf-8")


def _isolate_plugin_dirs(monkeypatch, tmp_path, user):
    """user: [(dir_name, provider_name, env_key)]"""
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


def _rebridge_warnings(caplog, name: str) -> int:
    """统计 caplog 里针对 name 的「已拒绝覆盖」WARNING 条数。"""
    return sum(
        1 for r in caplog.records
        if r.levelno >= logging.WARNING
        and name in r.getMessage()
        and "已拒绝覆盖" in r.getMessage()
    )


@pytest.mark.asyncio
async def test_double_bridge_rebridge_is_silent(monkeypatch, tmp_path, caplog):
    """同一档案桥两次 → 第二次静默 (无「已拒绝覆盖」WARNING), 档案仍带标记可解析"""
    caplog.set_level(logging.DEBUG, logger="core.plugin_registry")
    _isolate_plugin_dirs(monkeypatch, tmp_path,
                         [("dbl_probe", "regress-dbl-x", "REGRESS_DBL_X_KEY")])

    first = await pr.boot_plugin_layer()
    assert "regress-dbl-x" in first.get("llm_profiles", []), (
        f"首次 boot 应桥接注册独名档案, llm_profiles={first.get('llm_profiles')}")

    second = await pr.boot_plugin_layer()
    # 重桥 = 幂等 no-op: 该档案不再计入本次「新桥接」清单
    assert "regress-dbl-x" not in second.get("llm_profiles", []), (
        f"重桥不应再登记为新桥接, 却进了 llm_profiles={second.get('llm_profiles')}")
    # 自家重桥静默: 两次 boot 全程都没有「已拒绝覆盖」WARNING 指向它
    assert _rebridge_warnings(caplog, "regress-dbl-x") == 0, (
        "自家重桥不应打『已拒绝覆盖』WARNING (启动 WARNING 墙根因)")
    # 档案对象仍在 registry 且带插件桥接标记
    prof = ppr.get_profile("regress-dbl-x")
    assert prof is not None
    assert getattr(prof, "_bridged_from_plugin", False) is True


@pytest.mark.asyncio
async def test_genuine_builtin_conflict_still_warns(monkeypatch, tmp_path, caplog):
    """负面控制: 撞引擎内置 (未打标) 档案 → 仍 WARNING + 拒绝覆盖 (P0-2 不被误杀)"""
    caplog.set_level(logging.DEBUG, logger="core.plugin_registry")
    _isolate_plugin_dirs(monkeypatch, tmp_path,
                         [("dbl_builtin", "regress-builtin-y", "REGRESS_BUILT_Y_KEY")])
    # 直接注册一个「引擎内置」档案 (无插件桥接标记) — 模拟 providers/ 发现
    ppr.register_provider(ppr.ProviderProfile(name="regress-builtin-y"))
    before = ppr.get_profile("regress-builtin-y")
    assert before is not None and getattr(before, "_bridged_from_plugin", False) is False

    out = await pr.boot_plugin_layer()
    # 内置同名被拒绝: 不进本次桥接清单 + 内置对象不被换掉
    assert "regress-builtin-y" not in out.get("llm_profiles", [])
    assert ppr.get_profile("regress-builtin-y") is before
    # 仍打「已拒绝覆盖」WARNING (与自家重桥的静默形成对照)
    assert _rebridge_warnings(caplog, "regress-builtin-y") >= 1, (
        "真·内置冲突必须保留『已拒绝覆盖』WARNING (P0-2 保护语义)")
