"""回归守卫: 用户插件目录 discover() 调用时懒解析, 不在 import 期固化.

根因 (2026-09-23 插件系统审查):
  core/plugin_registry.py 模块级 `_USER_PLUGINS_DIR = data_path("plugins")`
  在 import 期固化。pytest 批量运行时模块常在**收集期**被 import
  (XIAOLEI_STATE_DIR 尚未进 env, autouse hermetic fixture 在测试体内才 setenv)
  → 固化值指向真实家目录 → hermetic state 目录里新建的用户插件发现不到。
  症状: test_regress_plugin_repo_root_inject 单独跑绿, 排在
  test_plugin_registry.py 之后批量跑必红 (order-dependent flake)。

修复: `_USER_PLUGINS_DIR = None` 哨兵, discover() 调用时
`data_path("plugins")` 懒解析 (测试仍可 monkeypatch 该属性指向临时目录)。

守卫目标:
  1. 模块被提前 import (无 hermetic env) 后, 测试体建立 state 目录探针插件,
     新 PluginManager discover(force=True) 必须发现 (跟随调用时 env, 不跟随
     import 时 env)。
  2. monkeypatch `_USER_PLUGINS_DIR` 显式指向临时目录时, 仍优先使用 patch 值
     (测试兼容语义不回归)。
"""
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _mk_user_plugin(base: Path, name: str, slug: str) -> Path:
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {slug}\nversion: 1.0.0\ndescription: lazy-resolve probe\n"
        "pip_dependencies: []\nhooks: []\n",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    return d


def test_user_dir_probe_discovered_at_call_time(monkeypatch):
    """探针建在 hermetic state 目录 — 必须被 discover() 发现 (跟随调用时 env)"""
    state = Path(os.environ.get("XIAOLEI_STATE_DIR"))
    assert state is not None  # hermetic conftest 保证

    probe_dir = state / "plugins"
    _mk_user_plugin(probe_dir, "lazy_probe", "lazy-probe")
    out = state / "plugins" / "lazy_probe"

    import core.plugin_registry as pr  # noqa: E402  此时模块可能已被收集期 import

    from core.plugin_registry import PluginManager
    pm = PluginManager()
    manifests = pm.discover(force=True)
    assert "lazy-probe" in manifests, (
        f"用户插件目录未按调用时 env 解析: manifests={list(manifests)} "
        f"(hermetic state 探针 {out} 未进发现列表)"
    )
    assert Path(manifests["lazy-probe"].location) == out


def test_monkeypatched_dir_still_wins(monkeypatch, tmp_path):
    """显式 monkeypatch _USER_PLUGINS_DIR 时, patch 值优先于懒解析"""
    monkeypatch.setattr("core.plugin_registry._USER_PLUGINS_DIR", tmp_path / "user")
    _mk_user_plugin(tmp_path / "user", "patched_probe", "patched-probe")
    monkeypatch.setattr("core.plugin_registry._BUNDLED_PLUGINS_DIR", tmp_path / "bundled")

    from core.plugin_registry import PluginManager
    pm = PluginManager()
    manifests = pm.discover(force=True)
    assert "patched-probe" in manifests
    assert manifests["patched-probe"].location == str(tmp_path / "user" / "patched_probe")


@pytest.mark.asyncio
async def test_boot_rescans_after_stale_discover_cache(monkeypatch, tmp_path):
    """全局单例 discover 缓存先于探针建立时, 本次 boot 仍须发现新插件

    症状 (与本文件第二个根因同源): boot_plugin_layer 前若有人调过
    pm.activate_all() (缓存了当时目录内容), 之后新建的用户插件在
    下次 boot 时不可见。修复: boot_plugin_layer 先 discover(force=True) 重扫。
    """
    import core.plugin_registry as pr
    from core.plugin_registry import get_plugin_manager, reset_plugin_manager

    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", tmp_path / "bundled")
    (tmp_path / "bundled").mkdir(exist_ok=True)
    user_dir = tmp_path / "user"
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", user_dir)
    user_dir.mkdir(exist_ok=True)

    reset_plugin_manager()
    pm = get_plugin_manager()
    pm.activate_all()  # 缓存: 此时 user 目录为空

    _mk_user_plugin(user_dir, "late_probe", "late-probe")  # 缓存之后才建

    await pr.boot_plugin_layer()
    state = get_plugin_manager().get_state()
    assert "late-probe" in state["activated"], (
        f"boot 未重扫用户插件目录 (stale discover 缓存): activated={state['activated']}"
    )
