# tests/regress/test_regress_plugin_reload_env_gate.py
"""回归守卫: /plugin reload 必须让 env 门控插件 (github_mcp 型) 读到新灌的 token.

根因 (2026-11-07 github_mcp 现场 + 2026-11-20 复核):
- github_mcp 的 register() 缺 GITHUB_PERSONAL_ACCESS_TOKEN 时静默 return,
  但模块 import 成功 → _activated[name]=True (register 没抛异常)。
- /plugin reload 走 PluginTools.reload_plugins → pm.set_enabled(全量, 增量 diff):
  增量口径只看 "未在 _activated 的才 activate" → 已激活的 github_mcp 不再调
  activate() → register() 永不重跑 → 用户配好 token 灌进 os.environ 后,
  reload 完 github-mcp 仍缺席 (与「配好 token 重启才生效」同型, 但 reload 是
  用户预期的热路径)。

守卫目标:
  1. reload_plugins 前必须强制 deactivate 已激活的非 llm 面插件 (清 _activated),
     让 register() 重跑、读得到新 env;
  2. 语义复刻: 假门控插件 (缺哨兵不注册) — 无 token 激活 → 灌 token →
     reload_plugins → MCP 注册成功; 无 token reload 则仍缺席 (反面对照);
  3. llm 面插件不被 reload 误撤 (纯知识档案, 撤了反丢 profile)。
hermetic: 假插件写进 XIAOLEI_STATE_DIR/plugins (conftest 指 tmp), 不碰 ~/.xiaolei。
"""
import os

import core.plugin_registry as pr

_SENTINEL = "REGRESS_RELOAD_ENV_GATE_TOKEN"
_LLM_SENTINEL = "REGRESS_RELOAD_LLM_SENTINEL"


def _write_fake_plugins(state_dir) -> None:
    """门控假插件 + llm 面假插件 (带 llm 标记, 用于验证 reload 不撤它)。"""
    plug = state_dir / "plugins" / "sentinel_gated"
    plug.mkdir(parents=True, exist_ok=True)
    (plug / "plugin.yaml").write_text(
        "name: sentinel_gated\nversion: '1.0'\n", encoding="utf-8")
    (plug / "__init__.py").write_text(
        "import os\n"
        "def register(ctx):\n"
        f'    if not os.environ.get("{_SENTINEL}", "").strip():\n'
        "        return\n"
        '    ctx.register_mcp_server(name="sentinel-gated-mcp", command="echo", transport="stdio")\n',
        encoding="utf-8",
    )
    plug2 = state_dir / "plugins" / "sentinel_llm"
    plug2.mkdir(parents=True, exist_ok=True)
    (plug2 / "plugin.yaml").write_text(
        "name: sentinel_llm\nversion: '1.0'\nllm: true\n", encoding="utf-8")
    (plug2 / "__init__.py").write_text(
        "def register(ctx):\n"
        "    ctx.register_llm_provider(\n"
        "        name='sentinel-llm', base_url='http://127.0.0.1:1')\n",
        encoding="utf-8",
    )


def test_reload_makes_gated_plugin_read_new_token(monkeypatch, tmp_path):
    """语义: 无 token 激活 → 灌 token → reload → MCP 注册 (旧 reload 必红)。"""
    import core.paths
    state = core.paths.state_dir()
    monkeypatch.delenv(_SENTINEL, raising=False)
    _write_fake_plugins(state)

    from cli.plugin_tools import PluginTools

    pm = pr.get_plugin_manager(force_new=True)
    pm.discover(force=True)
    pm.activate_all()
    assert "sentinel-gated-mcp" not in pm._mcp_servers, "无 token 门控插件必须缺席"
    assert pm._activated.get("sentinel_gated") is True, "模块 import 成功即 activated=True (根因)"

    # 用户配好 token (灌 os.environ, 同 /config set 修复后的行为)
    os.environ[_SENTINEL] = "token_on"
    try:
        PluginTools.reload_plugins()
    finally:
        os.environ.pop(_SENTINEL, None)

    assert "sentinel-gated-mcp" in pm._mcp_servers, (
        "reload 后 register() 必须重跑, 读到新灌的 token 并注册 MCP "
        "(旧增量 diff 不调 activate → 缺席)")


def test_reload_without_token_keeps_gate_closed(monkeypatch, tmp_path):
    """反面对照: 没 token reload, 门控插件仍缺席 (不误注册)。"""
    import core.paths
    state = core.paths.state_dir()
    monkeypatch.delenv(_SENTINEL, raising=False)
    _write_fake_plugins(state)

    from cli.plugin_tools import PluginTools
    pm = pr.get_plugin_manager(force_new=True)
    pm.discover(force=True)
    pm.activate_all()
    PluginTools.reload_plugins()
    assert "sentinel-gated-mcp" not in pm._mcp_servers


def test_reload_does_not_deactivate_llm_plugins(monkeypatch, tmp_path):
    """llm 面插件 (纯知识档案) 不被 reload 误撤 — 撤了反丢 profile。"""
    import core.paths
    state = core.paths.state_dir()
    monkeypatch.delenv(_SENTINEL, raising=False)
    _write_fake_plugins(state)

    from cli.plugin_tools import PluginTools
    pm = pr.get_plugin_manager(force_new=True)
    pm.discover(force=True)
    pm.activate_all()
    assert "sentinel-llm" in pm._llm_profiles, "llm 档案激活前置断言"
    PluginTools.reload_plugins()
    assert pm._activated.get("sentinel_llm") is True, "llm 面插件 reload 后仍须激活"


def test_reload_source_deactivates_non_llm_before_set_enabled():
    """源码守卫: reload_plugins 必须在 set_enabled 前 deactivate 非 llm 已激活插件。"""
    import inspect
    from cli.plugin_tools import PluginTools
    src = inspect.getsource(PluginTools.reload_plugins)
    i_deact = src.find("pm.deactivate(")
    i_set = src.find("pm.set_enabled(")
    assert i_deact > 0, "reload_plugins 缺强制 deactivate (env 门控修复)"
    assert i_deact < i_set, "deactivate 必须先于 set_enabled (先清 _activated 再重激活)"
    assert '"llm"' in src, "llm 面插件须豁免 (不撤)"
