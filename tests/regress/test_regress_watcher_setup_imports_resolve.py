"""回归守卫: watcher_setup 的热重载 import 路径必须真实可解析 (2026-11-14).

## 现场

`core/watcher_setup.py` 里三处写了 `from core.config_loader import ...`：
  第 34 行 `load_mcp_servers_config, load_agents_config`
  第 61 行 `auto_connect_mcp_servers`
  第 65 行 `register_agents_from_config`

但 `core/config_loader.py` **根本不存在**（真实实现只有
`core/engine/config_loader.py`，且其中原先没有 `load_mcp_servers_config`
/`load_agents_config`）。这段是 web 专属（`main.py:71` 调 `setup_file_watcher`），
CLI (`cli.py`) 不走 watcher，所以平时跑 CLI 毫无征兆 —— 一旦 web 进程里
`mcp/*.py` 或 `config/mcp_servers.yml` 变更触发回调，立刻
`ModuleNotFoundError: No module named 'core.config_loader'`，热重载静默死掉。

## 修复

1. import 改到真实模块 `core.engine.config_loader`；
2. 在 `core/engine/config_loader.py` 落地真实 `load_mcp_servers_config()`
   （历史 `config/mcp_servers.yml` 只读兼容 ∪ 插件系统已注册 MCP，按 name 去重）；
3. 删掉从未使用的 `load_agents_config` 引用。

## 契约（本文件锁死）

- `core/watcher_setup.py` 源码里不得再出现裸 `core.config_loader` import；
- `core.engine.config_loader` 的三个符号必须可导入；
- `setup_file_watcher` 真实走一遍注册链路后，`_on_mcp(..., "add", ...)`
  能把新建 MCP server 文件匹配到配置里的 server 名并真调 `quick_connect`
  （端到端，绝不只是"能 import"）。

注：测试环境未安装 `watchdog`（`core/watcher.py` 依赖它），所以 e2e 用例
把 `core.watcher` 桩模块塞进 `sys.modules` —— 被验证的是 watcher_setup 自身的
import/回调接线，而不是 watchdog 运行时。
"""

import inspect
import re
import sys
import types

import pytest


@pytest.fixture()
def patch_awesome_manager(monkeypatch):
    """core.mcp 包用 `import *` 把子模块名重绑成单例对象, 只能从 sys.modules 打补丁。"""

    def _apply(fake):
        mod = sys.modules["core.mcp.awesome_mcp_manager"]
        monkeypatch.setattr(mod, "awesome_mcp_manager", fake)
        return fake

    return _apply


@pytest.fixture()
def fake_watcher_module(monkeypatch):
    """提供一个不依赖 watchdog 的 core.watcher 桩 + 独立事件循环。"""
    state = {"last": None}

    class _FakeWatcher:
        def __init__(self, loop=None):
            self.callbacks = {}
            state["last"] = self

        def on_mcp_change(self, cb):
            self.callbacks["mcp"] = cb
            return self

        def on_config_mcp_change(self, cb):
            self.callbacks["cfg_mcp"] = cb
            return self

        def on_config_agents_change(self, cb):
            self.callbacks["cfg_agents"] = cb
            return self

        def on_persona_change(self, cb):
            self.callbacks["persona"] = cb
            return self

        def on_api_route_change(self, cb):
            self.callbacks["route"] = cb
            return self

        def on_plugin_change(self, cb):
            self.callbacks["plugin"] = cb
            return self

        def start(self):
            return True

        def stop(self):
            return None

    mod = types.ModuleType("core.watcher")
    mod.FileWatcher = _FakeWatcher
    monkeypatch.setitem(sys.modules, "core.watcher", mod)
    monkeypatch.setattr("api.route_manager.mount_route", lambda app, m: True)
    monkeypatch.setattr("api.route_manager.unmount_route", lambda app, m: True)

    # Python 3.12+ 不再隐式创建事件循环；watcher_setup 用 asyncio.get_event_loop()
    # 取循环（main.py 在 lifespan 里调用，天然有运行中的循环）。测试里显式给一个。
    import asyncio

    loop = asyncio.new_event_loop()
    monkeypatch.setattr(asyncio, "get_event_loop", lambda: loop)
    state["loop"] = loop
    yield state
    loop.close()


class _App:
    class state:  # noqa: N801
        pass


def _write_yml(tmp_path, body: str, monkeypatch) -> None:
    p = tmp_path / "mcp_servers.yml"
    p.write_text(body, encoding="utf-8")
    monkeypatch.setenv("XIAOLEI_MCP_SERVERS_YML", str(p))


def _empty_plugin_manager(monkeypatch):
    class _FakePM:
        def get_mcp_servers(self):
            return {}

    monkeypatch.setattr("core.plugin_registry.get_plugin_manager", lambda: _FakePM())


class _FakeManager:
    def __init__(self):
        self.connected = []
        self.disconnected = []

    async def quick_connect(self, server_name, timeout=15.0):
        self.connected.append(server_name)
        return {"ok": True}

    async def disconnect_server(self, server_name):
        self.disconnected.append(server_name)
        return True


def test_watcher_setup_has_no_bare_core_config_loader_import():
    """源码层面：不许再出现 `from core.config_loader` / `import core.config_loader`。"""
    import core.watcher_setup as ws

    src = inspect.getsource(ws)
    bad = [
        line
        for line in src.splitlines()
        if re.search(
            r"^\s*(from\s+core\.config_loader\b|import\s+core\.config_loader\b)", line
        )
    ]
    assert not bad, f"仍有指向不存在模块的 import: {bad}"
    assert "core.engine.config_loader" in src


def test_config_loader_symbols_importable():
    """三个符号必须可导入（load_mcp_servers_config 是本次新落地的）。"""
    from core.engine.config_loader import (  # noqa: F401
        load_mcp_servers_config,
        auto_connect_mcp_servers,
        register_agents_from_config,
    )

    assert callable(load_mcp_servers_config)
    assert callable(auto_connect_mcp_servers)
    assert callable(register_agents_from_config)


def test_load_mcp_servers_config_reads_yml_and_dedups(tmp_path, monkeypatch):
    """历史 yml 只读兼容：能按 name 列出 server，且不和插件注册重复。"""
    _write_yml(
        tmp_path,
        "servers:\n"
        "  calc-mcp:\n"
        "    command: python3\n"
        "    args: ['mcp/calc_mcp_server.py']\n"
        "  other-mcp:\n"
        "    command: python3\n"
        "    args: []\n",
        monkeypatch,
    )

    class _FakePM:
        def get_mcp_servers(self):
            return {"calc-mcp": object(), "plugin-only-mcp": object()}

    monkeypatch.setattr("core.plugin_registry.get_plugin_manager", lambda: _FakePM())

    from core.engine.config_loader import load_mcp_servers_config

    rows = load_mcp_servers_config()
    names = [r["name"] for r in rows]
    assert names.count("calc-mcp") == 1, f"yml 与插件重名未去重: {names}"
    assert "other-mcp" in names
    assert "plugin-only-mcp" in names
    calc = next(r for r in rows if r["name"] == "calc-mcp")
    assert calc["command"] == "python3"


def test_setup_file_watcher_on_mcp_add_connects_matched_server(
    monkeypatch, tmp_path, patch_awesome_manager, fake_watcher_module
):
    """端到端：新增 mcp/<x>_mcp_server.py → _on_mcp 匹配配置名 → 真调 quick_connect。"""
    _write_yml(
        tmp_path,
        "servers:\n  calculator-mcp:\n    command: python3\n    args: []\n",
        monkeypatch,
    )
    _empty_plugin_manager(monkeypatch)
    fake = patch_awesome_manager(_FakeManager())

    from core.watcher_setup import setup_file_watcher

    app = _App()
    assert setup_file_watcher(app) is True
    watcher = fake_watcher_module["last"]
    assert watcher is not None and "mcp" in watcher.callbacks

    import asyncio

    on_mcp = watcher.callbacks["mcp"]
    # calculator_mcp_server → calculator-mcp 应被 _match_mcp_server 匹配
    asyncio.run(on_mcp("calculator_mcp_server", "add", "mcp/calculator_mcp_server.py"))
    assert fake.connected == ["calculator-mcp"], f"未触发 quick_connect: {fake.connected}"

    # remove 分支走 disconnect_server(name)（原名，不做匹配）
    asyncio.run(on_mcp("calculator_mcp_server", "remove", "mcp/calculator_mcp_server.py"))
    assert fake.disconnected == ["calculator_mcp_server"]


def test_setup_file_watcher_on_cfg_handlers_resolve(
    monkeypatch, tmp_path, patch_awesome_manager, fake_watcher_module
):
    """config 变更回调也必须真的可解析（这两处原先是 `from core.config_loader`）。"""
    calls = []

    async def _fake_auto_connect():
        calls.append("auto_connect")

    def _fake_register():
        calls.append("register")
        return []

    monkeypatch.setattr(
        "core.engine.config_loader.auto_connect_mcp_servers", _fake_auto_connect
    )
    monkeypatch.setattr(
        "core.engine.config_loader.register_agents_from_config", _fake_register
    )
    _empty_plugin_manager(monkeypatch)
    patch_awesome_manager(_FakeManager())

    from core.watcher_setup import setup_file_watcher

    app = _App()
    assert setup_file_watcher(app) is True
    cbs = fake_watcher_module["last"].callbacks

    import asyncio

    asyncio.run(cbs["cfg_mcp"]())
    asyncio.run(cbs["cfg_agents"]())
    assert calls == ["auto_connect", "register"], calls


@pytest.mark.parametrize("action", ["add", "remove"])
def test_on_mcp_unmatched_name_is_noop(
    monkeypatch, tmp_path, action, patch_awesome_manager, fake_watcher_module
):
    """不匹配任何配置的 MCP 文件名：add 不连接；remove 依然断开原始名。"""
    _write_yml(
        tmp_path, "servers:\n  calculator-mcp:\n    command: python3\n", monkeypatch
    )
    _empty_plugin_manager(monkeypatch)
    fake = patch_awesome_manager(_FakeManager())

    from core.watcher_setup import setup_file_watcher

    app = _App()
    setup_file_watcher(app)
    on_mcp = fake_watcher_module["last"].callbacks["mcp"]

    import asyncio

    asyncio.run(on_mcp("unknownthing", action, "mcp/unknownthing.py"))
    if action == "add":
        assert fake.connected == [], f"不匹配却连接了: {fake.connected}"
    else:
        assert fake.disconnected == ["unknownthing"]
