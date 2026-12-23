"""回归守卫: 用户通道 (`~/.xiaolei/plugins`) 是唯一插件来源 —— 仓库 `plugins/`
存在时, import 期 LLM 档案桥接**仍必须**激活 user 通道的 llm 插件。

根因 (2026-11-10 实测):
  `_bridge_bundled_llm_profiles()` 旧实现只激活 `manifest.source == "bundled"`
  且 `manifest.llm` 的清单。而 `PluginManager.discover()` 是三通道 later-wins ——
  仓库 `plugins/` 与 `~/.xiaolei/plugins/` **同名并存**时, user 通道的清单会把
  同名 bundled 的 source 覆盖成 `"user"` → 于是 agnes / deepseek / glm /
  openrouter 四个厂商的 profile **一个都不注册**。
  症状: `test_regress_llm_timeout_unified`、`test_regress_plugin_llm_bridge`、
  `tests/v2/test_provider_hermes_style` 全红 (default_call_timeout 拿不到思考系数,
  route() 返回 None), 而删掉仓库 `plugins/` 后立刻转绿。

修复语义: 用户目录是唯一插件来源 → import 期桥接不看 source, 只认 `llm: true`
(纯声明档案, 无 env 门控, 不存在 dotenv 时序问题); 不带 llm 标记的插件
(env 门控 MCP 等) 照旧留给 `boot_plugin_layer()` (dotenv 之后) 激活。

守卫目标 (TDD 先红后绿):
  1) 仓库 bundled 目录存在但为空 + user 目录有 llm 插件 → import 期桥接后
     provider 可见 (旧实现必红: source=="user" 被 continue 掉)。
  2) 反面对照: user 目录里不带 `llm: true` 的插件, import 期**不激活**
     (env 门控插件必须留给 boot_plugin_layer, 不能提前激活被幂等封死)。
"""
from pathlib import Path

import pytest

import core.plugin_registry as pr
from core.engine import provider_registry as ppr


def _mk_llm_plugin(base: Path, dir_name: str, provider_name: str,
                   llm: bool = True) -> None:
    d = base / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {dir_name}\nversion: 1.0.0\ndescription: user-channel llm probe\n"
        f"llm: {'true' if llm else 'false'}\n"
        "pip_dependencies: []\nhooks: []\n",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(f'''
def register(ctx):
    ctx.register_llm_provider(
        name="{provider_name}",
        base_url="http://hermetic.local",
        env_vars=("REGRESS_USER_CHANNEL_KEY",),
        description="user-channel probe",
    )
''', encoding="utf-8")


def _isolate(monkeypatch, tmp_path):
    """仓库 bundled 目录存在(空) + user 目录由用例填 —— 复现 later-wins 场景。"""
    bundled = tmp_path / "bundled"
    bundled.mkdir(parents=True, exist_ok=True)
    user = tmp_path / "user"
    user.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", bundled)
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", user)
    from core.plugin_registry import reset_plugin_manager
    reset_plugin_manager()
    # import 期桥接是幂等全局标记 — 本用例要强制再跑一次
    monkeypatch.setattr(pr, "_bundled_bridge_done", False)
    return user


def test_user_channel_llm_plugin_registered_at_import_bridge(monkeypatch, tmp_path):
    """user 通道的 llm 插件必须被 import 期桥接激活 (旧实现因 source 过滤漏掉)"""
    _isolate(monkeypatch, tmp_path)
    user = tmp_path / "user"
    _mk_llm_plugin(user, "regress_user_llm", "regress-user-channel-llm")

    pr._bridge_bundled_llm_profiles()

    names = [p.name for p in ppr.list_profiles()]
    assert "regress-user-channel-llm" in names, (
        f"用户通道 llm 插件未被 import 期桥接激活 (profile 清单={names})"
    )


def test_plugin_without_llm_flag_still_deferred_to_boot(monkeypatch, tmp_path):
    """反面对照: 不带 llm 标记的用户插件, import 期不激活 (留给 boot_plugin_layer)"""
    _isolate(monkeypatch, tmp_path)
    user = tmp_path / "user"
    _mk_llm_plugin(user, "regress_user_mcp", "regress-user-channel-mcp", llm=False)

    pr._bridge_bundled_llm_profiles()

    names = [p.name for p in ppr.list_profiles()]
    assert "regress-user-channel-mcp" not in names, (
        "env 门控插件 (无 llm 标记) 不得在 import 期激活 —— 会被 _activated 幂等封死"
    )
