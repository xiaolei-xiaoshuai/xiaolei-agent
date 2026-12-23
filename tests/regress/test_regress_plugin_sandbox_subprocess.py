# tests/regress/test_regress_plugin_sandbox_subprocess.py
"""P1-1② 回归守卫: 插件子进程沙盒 (exec 隔离 + 工具 RPC + 崩溃自愈)

根因(整改执行记录 V1 遗留): 插件 __init__.py 在父进程 exec — 插件写坏
sys.modules / 起恶意线程 / 篡改进程 env 都会直接污染 agent 主进程。
修复: manifest sandbox: true (或 env XIAOLEI_PLUGIN_SANDBOX=1) 时,
插件加载+工具 handler 执行走独立子进程 (core/plugin_sandbox.py),
父进程只收 JSON 元数据; 子进程崩溃自动重启重试 1 次。

守卫 (hermetic — 临时插件目录 + 独立 PluginManager, 不碰 ~/.小雷版小龙虾):
  1. 子进程加载期写 env 不影响父进程 (隔离证明)
  2. 工具调用经 RPC 到子进程 handler 并回传结果
  3. requires_env 门控在子进程评好, 父进程直接消费 gate_pass
  4. 杀子进程后下次调用自动重启并成功 (自愈)
  5. 加载挂死 → activate 降级 False (不阻塞启动)
  6. 默认 in-process 路径不变 (对照: marker 确实进了父进程)
"""
import asyncio
import json
import os
import time

import pytest

import core.plugin_registry as pr
from core import plugin_sandbox


def _make_plugin(root, name, body, sandbox="true", extra_yaml=""):
    pdir = root / name
    pdir.mkdir(parents=True)
    (pdir / "plugin.yaml").write_text(
        f"name: {name}\nversion: '0.1'\nentry: __init__\nsandbox: {sandbox}\n{extra_yaml}",
        encoding="utf-8")
    (pdir / "__init__.py").write_text(body, encoding="utf-8")
    return pdir


_PROBE_PLUGIN = '''
import os
os.environ["XIAOLEI_SBX_MARKER"] = "1"  # 加载期写全局 env — 沙盒下必须只污染子进程

def register(ctx):
    def echo(args):
        return {"success": True, "echo": args}
    ctx.register_tool("sbx_echo", echo,
                      {"type": "object", "properties": {"msg": {"type": "string"}}})

    def gated(args):
        return {"success": True, "g": 1}
    ctx.register_tool("sbx_gated", gated, {"type": "object"},
                      requires_env=("XIAOLEI_SBX_GATED_ENV",))
'''


@pytest.fixture
def fresh_manager(monkeypatch, tmp_path):
    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", str(tmp_path))
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", str(tmp_path / "_none_"))
    monkeypatch.delenv("XIAOLEI_PLUGIN_SANDBOX", raising=False)
    monkeypatch.delenv("XIAOLEI_SBX_MARKER", raising=False)
    monkeypatch.delenv("XIAOLEI_SBX_GATED_ENV", raising=False)
    pm = pr.PluginManager()
    yield pm
    pm.shutdown_sandboxes()


def test_sandbox_isolates_load_side_effects(fresh_manager, tmp_path):
    _make_plugin(tmp_path, "sbx_probe", _PROBE_PLUGIN)
    assert fresh_manager.activate("sbx_probe") is True
    assert "XIAOLEI_SBX_MARKER" not in os.environ, "子进程加载期写 env 不得污染父进程"
    assert "sbx_probe" in fresh_manager.get_state()["sandboxed"]


def test_sandbox_tool_rpc_roundtrip(fresh_manager, tmp_path):
    _make_plugin(tmp_path, "sbx_probe", _PROBE_PLUGIN)
    fresh_manager.activate("sbx_probe")
    handler = fresh_manager.get_tools()["sbx_echo"].handler
    out = asyncio.run(handler({"msg": "hi"}))
    assert out["success"] is True
    assert out["echo"] == {"msg": "hi"}


def test_sandbox_gate_evaluated_in_child(fresh_manager, tmp_path):
    _make_plugin(tmp_path, "sbx_probe", _PROBE_PLUGIN)
    fresh_manager.activate("sbx_probe")
    gated = fresh_manager.get_tools()["sbx_gated"]
    assert gated.gate_pass is False, "缺 env 时子进程应评 gate_pass=False"
    assert pr._run_plugin_gate(gated) is False


def test_sandbox_crash_self_heal(fresh_manager, tmp_path):
    _make_plugin(tmp_path, "sbx_probe", _PROBE_PLUGIN)
    fresh_manager.activate("sbx_probe")
    handler = fresh_manager.get_tools()["sbx_echo"].handler
    worker = list(fresh_manager._sandbox_workers.values())[0]
    worker._proc.kill()  # 模拟子进程崩死
    out = asyncio.run(handler({"msg": "back"}))
    assert out["success"] is True and out["echo"] == {"msg": "back"}, "崩溃后应自动重启并成功"


def test_sandbox_load_timeout_degrades(fresh_manager, tmp_path):
    _make_plugin(tmp_path, "sbx_slow",
                 'import time\ndef register(ctx):\n    time.sleep(30)\n')
    ok = fresh_manager._activate_sandboxed(
        "sbx_slow", list(fresh_manager.discover(force=True).values())[0],
    ) if False else None  # _activate_sandboxed 需要 descriptor, 走 activate 但缩短 load 超时
    manifests = fresh_manager.discover(force=True)
    manifest = manifests["sbx_slow"]
    _orig = plugin_sandbox.DEFAULT_LOAD_TIMEOUT
    plugin_sandbox.DEFAULT_LOAD_TIMEOUT = 2
    try:
        ok = fresh_manager.activate("sbx_slow")
    finally:
        plugin_sandbox.DEFAULT_LOAD_TIMEOUT = _orig
    assert ok is False, "加载挂死必须降级失败, 不阻塞启动"
    assert "sbx_slow" in fresh_manager._load_errors


def test_inprocess_default_unchanged(fresh_manager, tmp_path):
    _make_plugin(tmp_path, "plain_probe", _PROBE_PLUGIN, sandbox="false")
    assert fresh_manager.activate("plain_probe") is True
    assert "XIAOLEI_SBX_MARKER" in os.environ, "in-process 默认路径语义不变 (加载期写 env 进父进程)"
    assert "plain_probe" not in fresh_manager.get_state()["sandboxed"]


def test_env_force_sandbox(monkeypatch, fresh_manager, tmp_path):
    _make_plugin(tmp_path, "plain_probe", _PROBE_PLUGIN, sandbox="false")
    monkeypatch.setenv("XIAOLEI_PLUGIN_SANDBOX", "1")
    assert fresh_manager.activate("plain_probe") is True
    assert "plain_probe" in fresh_manager.get_state()["sandboxed"]
    assert "XIAOLEI_SBX_MARKER" not in os.environ
