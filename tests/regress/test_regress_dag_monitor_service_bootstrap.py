"""回归守卫: DAG 监控服务启动兜底（2026-11-28「编排执行中监控页打不开」现场）。

现场：/orchestrate 的 B7 建机点在编排**执行中**就 `open` 了
http://127.0.0.1:8001/dag-monitor.html?runId=...，而 8001 服务（main.py）
的生命周期只有 Electron 桌面壳（ui/omb/electron-xlb/service.mjs）管着 ——
CLI 路径无人保证它活着 → 执行中自动开的标签页必然 ERR_CONNECTION_REFUSED；
编排结束后 chat_handler._start_electron_monitor 才拉起 Electron（连带 main.py）
→ 用户观感「只会在执行成功后才打得开，执行过程中打不开」。

修复：exec_context.ensure_dag_monitor_service() —— 自动打开浏览器**之前**：
探测 {base}/api/health（与 service.mjs 就绪探针同一口径）；不健康且 base 是
环回 → 后台 spawn 仓库 main.py（解释器优先 .venv，透传 AGENT_PORT）+ 有界
等待 XIAOLEI_DAG_MONITOR_WAIT（默认 30s，<=0 跳过等待）；非环回 base 只探测
不 spawn；起不来 → 返回 False，调用方照旧开浏览器 + 打「服务未就绪」准话。

本文件全 hermetic：monkeypatch 探测/spawn/时钟，不起真 main.py、不打真网络、
不写 ~/.xiaolei/。
"""

import inspect
import subprocess
import unittest.mock as mock

import pytest

from core.multi_agent_v2.orchestration import exec_context
from core.multi_agent_v2.orchestration.exec_context import (
    _monitor_host_is_loopback,
    _monitor_wait_s,
    ensure_dag_monitor_service,
    print_dag_monitor_url,
)

DEFAULT_BASE = "http://127.0.0.1:8001"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """每个用例从干净的 env 起步，用例结束清掉 run_id，防串场。"""
    for var in ("XIAOLEI_DAG_MONITOR_BASE", "XIAOLEI_DAG_MONITOR_WAIT"):
        monkeypatch.delenv(var, raising=False)
    exec_context.set_run_id("")
    exec_context._OPENED_MONITOR_RUNS.clear()
    yield
    exec_context.set_run_id("")
    exec_context._OPENED_MONITOR_RUNS.clear()


def _patch_probe(monkeypatch, value):
    """value: 恒值 或 序列（每次调用弹一个，弹完取末值）；返回调用记录。"""
    calls = []
    if isinstance(value, (list, tuple)):
        seq = list(value)

        def probe(base, timeout_s=2.0):
            calls.append((base, timeout_s))
            return seq.pop(0) if seq else seq[-1]
    else:
        def probe(base, timeout_s=2.0):
            calls.append((base, timeout_s))
            return value
    monkeypatch.setattr(exec_context, "_probe_monitor_base", probe)
    return calls


def _patch_sleep_noop(monkeypatch, advance_s=1.0):
    """时钟快进：sleep 不真睡，monotonic 每次调用前进 advance_s。"""
    clock = {"t": 0.0}

    def fake_sleep(_s):
        clock["t"] += advance_s

    def fake_monotonic():
        return clock["t"]

    monkeypatch.setattr(exec_context.time, "sleep", fake_sleep)
    monkeypatch.setattr(exec_context.time, "monotonic", fake_monotonic)
    return fake_sleep


# ── 1. 探测快路径：健康 → True，绝不 spawn ─────────────────────────────

def test_probe_healthy_fast_path_no_spawn(monkeypatch):
    calls = _patch_probe(monkeypatch, True)
    with mock.patch.object(exec_context, "_spawn_monitor_service",
                           side_effect=AssertionError("健康时不许 spawn")) as spawn:
        assert ensure_dag_monitor_service() is True
        spawn.assert_not_called()
    assert calls == [(DEFAULT_BASE, 2.0)]  # 只探一次，默认 2s 超时


# ── 2. 环回 + 不健康 → spawn + 有界等待直到就绪 ───────────────────────

def test_down_loopback_spawn_then_ready(monkeypatch):
    _patch_probe(monkeypatch, [False, False, True])  # 初探 F → 轮询 F → 轮询 T
    with mock.patch.object(exec_context, "_spawn_monitor_service",
                           return_value=True) as spawn:
        monkeypatch.setattr(exec_context, "_monitor_wait_s", lambda: 1.0)
        _patch_sleep_noop(monkeypatch, advance_s=1.0)
        assert ensure_dag_monitor_service() is True
    spawn.assert_called_once()


def test_spawn_wait_timeout_returns_false(monkeypatch):
    _patch_probe(monkeypatch, False)  # 探/轮/终探全 False
    with mock.patch.object(exec_context, "_spawn_monitor_service",
                           return_value=True) as spawn:
        monkeypatch.setattr(exec_context, "_monitor_wait_s", lambda: 0.5)
        _patch_sleep_noop(monkeypatch, advance_s=0.5)
        assert ensure_dag_monitor_service() is False
    spawn.assert_called_once()


def test_wait_zero_skips_poll_loop(monkeypatch):
    """XIAOLEI_DAG_MONITOR_WAIT=0（或 <=0）→ 不轮询，只初探 + 终探一次。"""
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_WAIT", "0")
    calls = _patch_probe(monkeypatch, False)
    sleep_called = []
    monkeypatch.setattr(exec_context.time, "sleep",
                        lambda _s: sleep_called.append(_s))
    with mock.patch.object(exec_context, "_spawn_monitor_service",
                           return_value=True):
        assert ensure_dag_monitor_service() is False
    assert sleep_called == []
    assert len(calls) == 2  # 初探 + 终探，无轮询


# ── 3. 非环回 base：只探测、绝不 spawn ─────────────────────────────────

def test_custom_base_probe_only_never_spawn(monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_BASE", "http://10.1.2.3:9999")
    _patch_probe(monkeypatch, False)
    with mock.patch.object(exec_context, "_spawn_monitor_service",
                           side_effect=AssertionError("远程 base 不许 spawn")) as spawn:
        assert ensure_dag_monitor_service() is False
    spawn.assert_not_called()


def test_spawn_failure_returns_false(monkeypatch):
    _patch_probe(monkeypatch, False)
    with mock.patch.object(exec_context, "_spawn_monitor_service",
                           return_value=False):
        assert ensure_dag_monitor_service() is False


# ── 4. 环回判定（spawn 资格） ──────────────────────────────────────────

@pytest.mark.parametrize("base,expected", [
    ("http://127.0.0.1:8001", True),
    ("http://localhost:8001", True),
    ("http://127.0.0.1:8005", True),
    ("http://10.0.0.5:8001", False),
    ("http://example.com", False),
    ("", False),
])
def test_loopback_host_detection(base, expected):
    assert _monitor_host_is_loopback(base) is expected


# ── 5. spawn 语义：AGNET_PORT 透传 + 分离会话 + 优先 .venv 解释器 ─────

def test_spawn_sets_agent_port_detached_and_venv_python(monkeypatch):
    captured = {}

    def fake_popen(args, **kw):
        captured["args"] = args
        captured.update(kw)
        return mock.Mock()

    with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
        assert exec_context._spawn_monitor_service("http://127.0.0.1:8005") is True
    args = captured["args"]
    assert args[1].endswith("main.py")
    assert args[0].endswith(".venv/bin/python")  # 仓库 .venv 优先
    assert captured["env"]["AGENT_PORT"] == "8005"
    assert captured["start_new_session"] is True
    assert captured["stdout"] is subprocess.DEVNULL


def test_spawn_default_base_passes_default_port():
    """base 无端口（默认 8001）→ AGENT_PORT 取 8001，不硬编码错端口。"""
    captured = {}

    def fake_popen(args, **kw):
        captured["env"] = kw["env"]
        return mock.Mock()

    with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
        exec_context._spawn_monitor_service("http://127.0.0.1")
    assert captured["env"]["AGENT_PORT"] == "8001"


# ── 6. 等待窗口 env 解析 ───────────────────────────────────────────────

def test_wait_s_env_parse(monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_WAIT", "3")
    assert _monitor_wait_s() == 3.0
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_WAIT", "abc")
    assert _monitor_wait_s() == 30.0  # 非法值回默认（真机冷启动 ~14s，10s 不够）
    monkeypatch.delenv("XIAOLEI_DAG_MONITOR_WAIT", raising=False)
    assert _monitor_wait_s() == 30.0


# ── 7. print_dag_monitor_url：开浏览器前先兜底 + 未就绪打准话 ─────────

def _capture_cli_prints(monkeypatch):
    infos, warns = [], []
    monkeypatch.setattr(exec_context.cli.colors, "print_info",
                        lambda msg, *a, **k: infos.append(str(msg)))
    monkeypatch.setattr(exec_context.cli.colors, "print_warning",
                        lambda msg, *a, **k: warns.append(str(msg)))
    return infos, warns


def test_print_url_warns_when_service_unreachable(monkeypatch):
    exec_context.set_run_id("1795842912_5203305b")
    infos, warns = _capture_cli_prints(monkeypatch)
    opened = []
    monkeypatch.setattr(exec_context, "ensure_dag_monitor_service",
                        lambda: False)
    with mock.patch.object(subprocess, "Popen",
                           side_effect=lambda args, **kw: opened.append(args)):
        print_dag_monitor_url()
    joined = "\n".join(infos)
    assert "http://127.0.0.1:8001/dag-monitor.html?runId=1795842912_5203305b" in joined
    assert any("未就绪" in w for w in warns)          # 准话：服务没起，别怪页面
    assert opened == [["open", "http://127.0.0.1:8001/dag-monitor.html?runId=1795842912_5203305b"]]
    # 起不来也照旧开浏览器（标签页留着，服务起来后刷新即可）


def test_print_url_no_warn_when_reachable(monkeypatch):
    exec_context.set_run_id("123_abcd")
    infos, warns = _capture_cli_prints(monkeypatch)
    monkeypatch.setattr(exec_context, "ensure_dag_monitor_service", lambda: True)
    with mock.patch.object(subprocess, "Popen"):
        print_dag_monitor_url()
    assert warns == []
    assert any("123_abcd" in i for i in infos)


def test_print_url_noop_without_run_id(monkeypatch):
    exec_context.set_run_id("")
    infos, warns = _capture_cli_prints(monkeypatch)
    with mock.patch.object(subprocess, "Popen",
                           side_effect=AssertionError("无 run_id 不许开浏览器")):
        print_dag_monitor_url()
    assert infos == [] and warns == []


def test_custom_base_url_follows_env(monkeypatch):
    """XIAOLEI_DAG_MONITOR_BASE 自定义 → URL 跟随（不写死 8001）。"""
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_BASE", "http://127.0.0.1:9009/")
    exec_context.set_run_id("9_zz")
    infos, _ = _capture_cli_prints(monkeypatch)
    opened = []
    monkeypatch.setattr(exec_context, "ensure_dag_monitor_service", lambda: True)
    with mock.patch.object(subprocess, "Popen",
                           side_effect=lambda args, **kw: opened.append(args)):
        print_dag_monitor_url()
    assert opened == [["open", "http://127.0.0.1:9009/dag-monitor.html?runId=9_zz"]]


# ── 8. 源码结构守卫：兜底调用必须先于 open（防退化回「裸 open 死链」）──

def test_source_guard_ensure_called_before_open():
    src = inspect.getsource(print_dag_monitor_url)
    i_ensure = src.find("ensure_dag_monitor_service()")
    i_open = src.find('["open", url]')
    assert i_ensure != -1, "print_dag_monitor_url 必须先兜底监控服务"
    assert i_open != -1
    assert i_ensure < i_open, "兜底必须发生在打开浏览器之前（否则退回旧死链行为）"


# ── 9. 双通道去重：同一 run 只开一个监控面（浏览器 tab / Electron 窗）──

def test_claim_monitor_open_is_first_win_per_run():
    """同一 runId 首次认领 True，之后 False；不同 runId 各自可认领。"""
    from core.multi_agent_v2.orchestration.exec_context import claim_monitor_open

    assert claim_monitor_open("run_A") is True
    assert claim_monitor_open("run_A") is False
    assert claim_monitor_open("run_B") is True
    assert claim_monitor_open("") is False  # 无 runId 不认领


def test_print_url_second_call_does_not_open_browser_again(monkeypatch):
    """编排期建机点已开过 → 结尾重复调用不再开第二个浏览器 tab。"""
    exec_context.set_run_id("dup_run_1")
    _capture_cli_prints(monkeypatch)
    monkeypatch.setattr(exec_context, "ensure_dag_monitor_service", lambda: True)
    opened = []
    with mock.patch.object(subprocess, "Popen",
                           side_effect=lambda args, **kw: opened.append(args)):
        print_dag_monitor_url()
        print_dag_monitor_url()
    assert len(opened) == 1, "同一 run 只能开一次浏览器 tab"


def test_electron_window_skipped_when_browser_already_claimed(monkeypatch):
    """浏览器 tab 已认领 → Electron 监控窗不再重复弹；未认领时正常弹。"""
    from cli.handlers.chat_handler import ChatHandler

    h = ChatHandler(mock.Mock())
    spawned = []
    with mock.patch.object(subprocess, "Popen",
                           side_effect=lambda args, **kw: spawned.append(args)):
        h._start_electron_monitor("claimed_run")
        assert len(spawned) == 1  # 没人认领过 → 正常弹 Electron

        exec_context._OPENED_MONITOR_RUNS.add("claimed_run")
        h._start_electron_monitor("claimed_run")
        assert len(spawned) == 1, "浏览器已开过 → 不再重复弹 Electron 窗"
