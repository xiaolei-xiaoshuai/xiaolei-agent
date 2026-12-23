"""守卫: /plugin create | /plugin list | /plugin reload 必须真读写外部插件目录.

2026-11-14 现场: 用户问 agent「怎么给自己配插件/MCP」，agent 答的是老布局
(`config/mcp_servers.yml` / 仓库 `plugins/` / 裸 `.env`)，而真实唯一来源是
`~/.xiaolei/plugins/<name>/`。顺着现场核对还发现两条"指路指到死路"的老实现：

1. `cli/plugin_tools.py` 是空壳 —— `create` 只打印"创建成功"却**一个文件都不写**，
   `list` 硬编码 `["default","workflow","automate","mcp"]` 四个并不存在的插件。
2. `/plugin reload` 把 `get_enabled()` 原样回写 → 新建的插件目录虽被 discover 到，
   "从未启用过"所以不在列表里 → reload 完新插件仍不出现（用户以为没生效）。

本守卫锁定: 生成的骨架真实落盘且不含绝对路径；重名/非法名拒绝；reload 认得新插件。
"""
import re

import pytest

from cli import plugin_tools as ptools


def _read(p):
    return p.read_text(encoding="utf-8")


def test_create_writes_real_plugin_scaffold(tmp_path):
    d = tmp_path / "plugins"
    # 直接驱动 async 方法（不引 asyncio.run 的包装，避免与其它用例的 loop 冲突）
    import asyncio
    out = asyncio.run(ptools.PluginTools.create_plugin("demo_plugin", base_dir=d))

    assert out == d / "demo_plugin"
    assert (out / "plugin.yaml").is_file()
    assert (out / "__init__.py").is_file()
    assert (out / "README.md").is_file()

    manifest = _read(out / "plugin.yaml")
    assert "name: demo_plugin" in manifest
    assert "version" in manifest

    entry = _read(out / "__init__.py")
    assert "def register(ctx):" in entry
    assert "ctx.register_tool(" in entry, "骨架必须示范一个真实注册面"
    assert "Path(__file__)" in entry, "骨架必须教用 __file__ 定位，而不是绝对路径"
    # 不许把开发机路径焊进生成物
    assert "/Users/" not in entry and "/Volumes/" not in entry

    readme = _read(out / "README.md")
    assert ".xiaolei/plugins" in readme, "README 必须写明唯一来源"
    assert "/plugin reload" in readme, "README 必须给生效方式"


def test_create_refuses_duplicate(tmp_path):
    import asyncio
    d = tmp_path / "plugins"
    assert asyncio.run(ptools.PluginTools.create_plugin("dup", base_dir=d))
    assert asyncio.run(ptools.PluginTools.create_plugin("dup", base_dir=d)) is None


@pytest.mark.parametrize("bad", ["", "Bad Name", "../escape", "a/b", "-lead"])
def test_create_rejects_bad_names(tmp_path, bad):
    import asyncio
    assert asyncio.run(
        ptools.PluginTools.create_plugin(bad, base_dir=tmp_path / "plugins")) is None
    assert not (tmp_path / "plugins").exists(), "非法名不许建目录"


def test_list_plugins_lists_real_manifests_not_fake_names(tmp_path, capsys):
    import asyncio
    from core.plugin_registry import PluginManager

    d = tmp_path / "plugins"
    asyncio.run(ptools.PluginTools.create_plugin("real_one", base_dir=d))

    # 用独立 PM 指向临时插件目录（不碰 ~/.xiaolei）
    pm = PluginManager()
    import core.plugin_registry as pr
    old = pr._USER_PLUGINS_DIR
    pr._USER_PLUGINS_DIR = d
    old_mgr = pr._manager
    pr._manager = pm
    try:
        got = asyncio.run(ptools.PluginTools.list_plugins(base_dir=d))
    finally:
        pr._USER_PLUGINS_DIR = old
        pr._manager = old_mgr

    assert [m.name for m in got] == ["real_one"]
    out = capsys.readouterr().out
    assert "real_one" in out
    for fake in ("default", "workflow", "automate"):
        assert re.search(rf"•\s+{fake}\b", out) is None, f"假的插件名 {fake} 还在列表里"


def test_reload_activates_newly_created_plugin(tmp_path):
    """新目录 + reload 必须激活它（旧实现按 get_enabled 回写 → 永远不激活）。"""
    import asyncio
    import core.plugin_registry as pr
    from core.plugin_registry import PluginManager

    d = tmp_path / "plugins"
    asyncio.run(ptools.PluginTools.create_plugin("fresh_plugin", base_dir=d))

    pm = PluginManager()
    old = pr._USER_PLUGINS_DIR
    old_mgr = pr._manager
    pr._USER_PLUGINS_DIR = d
    pr._manager = pm
    try:
        res = ptools.PluginTools.reload_plugins(v2reg=None)
    finally:
        pr._USER_PLUGINS_DIR = old
        pr._manager = old_mgr

    assert "fresh_plugin" in res.get("activated", []), res
    assert pm._activated.get("fresh_plugin") is True
    assert "fresh_plugin_hello" in pm.get_tools(), "骨架里的示例工具应已注册"
