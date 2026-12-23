# tests/regress/test_regress_plugin_toggle_incremental.py
"""回归守卫: 新系统 PluginManager 增量开关 (Step 2 开关面合一)

行为契约 (2026-10-02 旧插件系统退役方案 Step 2):
  1. toggle/activate 开一个 bundled 插件 (sample_greeting) 后, 其工具 (greet)
     经 boot 路径进 V2 ToolRegistry (plugins toolset, tags 含 plugin);
  2. deactivate 关后, 该工具撤出 V2 ToolRegistry (greet 不在 _tools, 且 plugins
     toolset 组不再含它);
  3. 状态持久化 roundtrip: save_state 写 enabled 进 data/plugin_state.json,
     load_state 读回 → get_state['enabled'] 一致;
  4. 旧 enabled_plugins 里新系统不存在的名 → load_state WARNING 列出 (不静默吞);
  5. cli/plugin_picker.py 的 apply_plugin_live 不再依赖旧系统
     apply_enabled_delta (已切到新系统 set_enabled)。

为何单独守卫: 开关面合一是双系统退役的关键承重点 — 旧系统退役后,
"开关增量的活单例同步 (工具撤出/加入 + MCP 断连) + 状态持久化迁移"
是防"关掉一个插件工具还在 / 开了一轮下一会话不生效"回归的唯一屏障。
"""
import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _hermetic_sample_greeting(tmp_path, monkeypatch):
    """2026-11-10: 仓库 plugins/ 退役 (用户目录是唯一来源) → 原 bundled
    sample_greeting 不存在了。本文件守的是"开关增量 + 通电"机制, 不是随仓库
    分发的某个具体插件, 故在 tmp 用户目录造一个等价插件 (name 仍为
    sample_greeting, 注册 greet 工具 + on_session_end 钩子)。"""
    import core.plugin_registry as pr
    bundled = tmp_path / "_bundled"
    user = tmp_path / "_user"
    bundled.mkdir(parents=True, exist_ok=True)
    d = user / "sample_greeting"
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        'name: sample_greeting\nversion: 1.0.0\n'
        'description: "示例插件: 注册一个问候工具, 验证 PluginManager 可插拔"\n'
        'pip_dependencies: []\nhooks: [on_session_end]\n', encoding="utf-8")
    (d / "__init__.py").write_text('''
def _greet(*args, **kwargs):
    payload = dict(kwargs)
    if args and isinstance(args[0], dict):
        payload.update(args[0])
    name = payload.get("name") or "朋友"
    greeting = payload.get("greeting") or "你好"
    return {"greeting": f"{greeting}, {name}!"}


def register(ctx):
    ctx.register_tool(
        name="greet",
        handler=_greet,
        schema={"description": "向指定的人打招呼",
                "parameters": {"type": "object",
                               "properties": {"name": {"type": "string"}}}},
        toolset="misc",
    )
''', encoding="utf-8")
    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", bundled)
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", user)
    pr.reset_plugin_manager()
    yield
    pr.reset_plugin_manager()


# ── 独立 PluginManager 工厂 (不碰全局单例, 防跨测试污染) ──
def _fresh_pm():
    import core.plugin_registry as pr
    pm = pr.PluginManager()
    # 强制重扫, 看到 bundled plugins/ (sample_greeting)
    pm.discover(force=True)
    return pm


def _fresh_v2reg():
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry
    return ToolRegistry()


def test_toggle_on_registers_tool_into_v2():
    """toggle 开一个 bundled 插件 → 其工具进 V2 ToolRegistry (plugins toolset)。

    走全局单例 (boot_plugin_layer 用它), 防 fresh pm 与 boot 失联。
    """
    import core.plugin_registry as pr
    pr.reset_plugin_manager()
    pm = pr.get_plugin_manager()
    pm.discover(force=True)
    v2reg = _fresh_v2reg()

    # 开 sample_greeting (bundled, 注册 greet 工具)
    ok = pm.toggle("sample_greeting", True)
    assert ok, "sample_greeting 应激活成功"
    assert "greet" in pm.get_tools(), "greet 应在 PluginManager._tools"

    # boot 路径把工具并进 V2 ToolRegistry (plugins toolset)
    async def _run():
        return await pr.boot_plugin_layer(v2reg)

    out = asyncio.new_event_loop().run_until_complete(_run())
    assert "greet" in out.get("tools", {}), "greet 应经 boot 进 V2"
    assert "greet" in v2reg._tools, "greet 应在 V2 _tools"
    td = v2reg._tools["greet"]
    assert "plugin" in (td.tags or []), "greet 应带 plugin tag"
    pr.reset_plugin_manager()


def test_toggle_off_removes_tool_from_v2():
    """toggle 关后, 该工具撤出 V2 ToolRegistry (plugins toolset + _tools)。

    走全局单例 (boot_plugin_layer 用它), 防 fresh pm 与 boot 失联。
    """
    import core.plugin_registry as pr
    pr.reset_plugin_manager()
    pm = pr.get_plugin_manager()
    pm.discover(force=True)
    v2reg = _fresh_v2reg()

    async def _run():
        # 先开: boot 通电 → greet 进 V2
        await pr.boot_plugin_layer(v2reg)
        assert "greet" in v2reg._tools, "greet 应先在 V2"
        # 关 sample_greeting → deactivate 撤出 pm._tools
        pm.toggle("sample_greeting", False)
        assert "greet" not in pm.get_tools(), "greet 应撤出 pm._tools"
        # _sync_tools 撤出 V2 ToolRegistry (plugins toolset 组 + _tools)
        pm._sync_tools_to_v2(v2reg)
        assert "greet" not in v2reg._tools, "greet 应撤出 V2 _tools"

    asyncio.new_event_loop().run_until_complete(_run())
    pr.reset_plugin_manager()


def test_state_persistence_roundtrip(tmp_path, monkeypatch):
    """save_state → load_state roundtrip: enabled 字段一致。"""
    import core.plugin_registry as pr

    pm = _fresh_pm()
    state_file = tmp_path / "plugin_state.json"

    # 开 sample_greeting + 持久化
    pm.toggle("sample_greeting", True)
    pm.save_state(str(state_file))
    _data = json.loads(state_file.read_text(encoding="utf-8"))
    assert "sample_greeting" in _data.get("enabled", []), "save_state 应写 enabled"
    assert "sample_greeting" in _data.get("enabled_plugins", []), "save_state 应写 enabled_plugins (迁移旧字段)"

    # 新单例 load_state 读回 → get_state['enabled'] 一致
    pm2 = pr.PluginManager()
    pm2.discover(force=True)
    res = pm2.load_state(str(state_file))
    assert "sample_greeting" in res.get("activated", []), "load_state 应激活 sample_greeting"
    assert "sample_greeting" in pm2.get_state()["enabled"], "get_state['enabled'] 应含 sample_greeting"


def test_load_state_unknown_names_warn(tmp_path, caplog):
    """旧 enabled_plugins 里新系统不存在的名 → WARNING 列出, 不静默吞。"""
    import core.plugin_registry as pr

    pm = _fresh_pm()
    state_file = tmp_path / "plugin_state.json"
    # 旧系统 enabled_plugins 含一个 bundled 不存在的名字
    state_file.write_text(json.dumps({
        "enabled_plugins": ["sample_greeting", "ghost-plugin"],
    }), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="core.plugin_registry"):
        res = pm.load_state(str(state_file))
    # ghost-plugin 被识别为 unknown (不在 bundled)
    assert "ghost-plugin" in res.get("unknown", []), "ghost-plugin 应在 unknown"
    assert "sample_greeting" in res.get("activated", []) or "sample_greeting" in res.get("deactivated", []), \
        "sample_greeting 应被处理"
    # WARNING 应列出 ghost-plugin
    _warns = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("ghost-plugin" in w for w in _warns), f"应 WARNING 列出 ghost-plugin: {_warns}"


def test_apply_plugin_live_uses_new_system(monkeypatch):
    """cli/plugin_picker.apply_plugin_live 已切到新系统 set_enabled, 不依赖旧 apply_enabled_delta。"""
    import cli.plugin_picker as picker

    async def _run():
        return await picker.apply_plugin_live(set(), {"sample_greeting"})

    res = asyncio.new_event_loop().run_until_complete(_run())
    # 保留旧键名 (task_handler 兼容)
    assert "loaded" in res and "unloaded" in res and "mcp_failed" in res
    # 走新系统: get_state['enabled'] 应含 sample_greeting
    import core.plugin_registry as pr
    pm = pr.get_plugin_manager()
    assert "sample_greeting" in pm.get_state()["enabled"], "apply_plugin_live 应走新系统 set_enabled"


if __name__ == "__main__":
    import sys
    # 简易自跑 (pytest 优先)
    _tests = [
        test_toggle_on_registers_tool_into_v2,
        test_toggle_off_removes_tool_from_v2,
    ]
    for _t in _tests:
        _t()
        print(f"PASS {_t.__name__}")
    print("toggle 核心守卫 PASS (tmp/caplog 守卫需 pytest 跑)")
