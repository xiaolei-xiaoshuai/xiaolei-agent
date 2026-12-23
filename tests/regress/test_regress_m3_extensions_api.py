"""回归守卫: M3 扩展广场数据层 api/extensions.py 的 5 个函数 (2026-10-24).

## 契约（本文件锁死）

/api/extensions/{plugins,tools,mcp,providers,dashboard} 背后 5 个聚合函数的
**形状 + 优雅降级**（异常给空表/0 + note，不炸路由）：

1. list_plugins — PluginManager.get_state 口径: 三通道 manifest 行 (name/description/
   channel/facets/sandbox/enabled/version), total=len, 注册表不可用 → 空表+note;
2. list_tools — ToolRegistry._tools: builtin/mcp 分桶计数, 空表如实给 note
   （"首回合后生成"）, 新进程空表是事实不假装;
3. list_mcp — config yml ∪ 插件注册: 同名以插件信息覆盖 source, tool_count 取
   _mcp_registry 真值（未展开=None）;
4. list_providers — 档案行带 available（env 凭据在位）, 注册表异常 → 空表+note;
5. dashboard — 账本 JSONL + llm_latency.jsonl 聚合, 坏行/缺文件全静默跳过.

全 hermetic: 插件管理器/工具注册表/provider 注册表/账本根/延迟日志/mcp yml
全部 monkeypatch 到 tmp, 不碰生产目录, 不读真插件代码.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import api.extensions as ext


def _fake_pm(tmp: Path):
    """PluginManager 假件: 2 manifest (bundled/user) + 1 mcp 注册 + enabled 集合。"""
    manifest = {
        "alpha": SimpleNamespace(
            description="样例插件", source="bundled", sandbox=True,
            version="1.0", location=tmp, entry="__init__"),
        "beta": SimpleNamespace(
            description="", source="user", sandbox=False,
            version="", location=tmp, entry="__init__"),
    }
    pm = SimpleNamespace(
        discover=lambda: manifest,
        get_enabled=lambda: ["alpha"],
        get_mcp_servers=lambda: {
            "gamma": SimpleNamespace(transport="stdio", command="python -m gamma",
                                     url="", source_plugin="gamma_plugin"),
        },
    )
    return pm


def test_list_plugins_rows_and_total(monkeypatch, tmp_path):
    import core.plugin_registry as pr

    monkeypatch.setattr(pr, "get_plugin_manager", lambda: _fake_pm(tmp_path))
    out = ext.list_plugins()
    assert out["total"] == 2 and [p["name"] for p in out["plugins"]] == ["alpha", "beta"]
    a = out["plugins"][0]
    assert a["channel"] == "bundled" and a["sandbox"] is True and a["enabled"] is True
    assert out["plugins"][1]["enabled"] is False and out["plugins"][1]["version"] == ""


def test_list_plugins_degrades_when_registry_unavailable(monkeypatch):
    import core.plugin_registry as pr

    def boom():
        raise RuntimeError("no plugin layer")

    monkeypatch.setattr(pr, "get_plugin_manager", boom)
    out = ext.list_plugins()
    # 优雅降级: 空表 + 非空 note（get_plugin_manager 抛错走"插件发现失败"分支）
    assert out["plugins"] == [] and out["total"] == 0 and out.get("note")


def test_list_tools_bucket_counts_and_empty_note(monkeypatch):
    from core.multi_agent_v2.tools import tool_registry as tr

    reg = SimpleNamespace(
        _tools={
            "read_file": SimpleNamespace(server="__builtin__", description="读",
                                         parameters={"properties": {"path": {}}}),
            "calc": SimpleNamespace(server="calc-server", description="算",
                                   parameters=None),
        },
        _mcp_registry={},
    )
    monkeypatch.setattr(tr, "get_tool_registry", lambda: reg)
    out = ext.list_tools()
    assert out["total"] == 2 and out["builtin_count"] == 1 and out["mcp_count"] == 1
    rows = {t["name"]: t for t in out["tools"]}
    assert rows["read_file"]["source"] == "builtin" and rows["read_file"]["param_keys"] == ["path"]
    assert rows["calc"]["source"] == "mcp" and rows["calc"]["server"] == "calc-server"
    assert out["note"] == ""

    # 新进程空表 → 如实 note, 不假装
    empty = SimpleNamespace(_tools={}, _mcp_registry={})
    monkeypatch.setattr(tr, "get_tool_registry", lambda: empty)
    out2 = ext.list_tools()
    assert out2["total"] == 0 and "首" in out2["note"] or "尚未初始化" in out2["note"]


def test_list_mcp_merges_yaml_plugin_and_counts(monkeypatch, tmp_path):
    import core.plugin_registry as pr
    from core.multi_agent_v2.tools import tool_registry as tr

    yml = tmp_path / "mcp_servers.yml"
    yml.write_text(
        "servers:\n"
        "  alpha:\n    command: python -m alpha\n    args: ['--x']\n    description: 甲\n"
        "  beta:\n    url: http://127.0.0.1:9999\n",
        encoding="utf-8")
    monkeypatch.setenv("XIAOLEI_MCP_SERVERS_YML", str(yml))
    monkeypatch.setattr(pr, "get_plugin_manager", lambda: _fake_pm(tmp_path))
    monkeypatch.setattr(tr, "get_tool_registry", lambda: SimpleNamespace(
        _tools={}, _mcp_registry={"alpha": 3, "gamma": 1}))
    out = ext.list_mcp()
    assert out["total"] == 3
    rows = {s["name"]: s for s in out["servers"]}
    assert rows["alpha"]["transport"] == "stdio"
    assert rows["alpha"]["command"] == "python -m alpha --x"
    assert rows["alpha"]["tool_count"] == 3
    assert rows["beta"]["transport"] == "http" and rows["beta"]["url"].endswith(":9999")
    assert rows["beta"]["tool_count"] is None
    assert rows["gamma"]["source"] == "plugin:gamma_plugin" and rows["gamma"]["tool_count"] == 1


def test_list_providers_availability_from_env(monkeypatch, tmp_path):
    import core.engine.provider_registry as preg

    profiles = [
        SimpleNamespace(name="agnes", display_name="Agnes", env_vars=("AGNES_KEY",),
                       default_model="agnes-3.0-flash", model_keyword="agnes",
                       auth_type="api_key", supports_vision=True, force_non_stream=False,
                       model_passthrough=True),
        SimpleNamespace(name="deepseek", display_name="DeepSeek", env_vars=("DEEPSEEK_KEY",),
                       default_model="deepseek-chat", model_keyword="deepseek",
                       auth_type="api_key", supports_vision=False, force_non_stream=False,
                       model_passthrough=False),
    ]
    monkeypatch.setattr(preg, "list_profiles", lambda: profiles)
    monkeypatch.setenv("AGNES_KEY", "sk-x")
    monkeypatch.delenv("DEEPSEEK_KEY", raising=False)
    out = ext.list_providers()
    assert out["total"] == 2
    assert {p["name"]: p["available"] for p in out["providers"]} == {
        "agnes": True, "deepseek": False}
    assert out["providers"][0]["supports_vision"] is True


def _write_ledger(root: Path, user: str, session: str, entries):
    d = root / user
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{datetime.now():%Y-%m}.jsonl"
    with open(f, "a", encoding="utf-8") as fh:
        for role, content in entries:
            fh.write(json.dumps({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "session_id": session, "role": role, "content": content,
            }, ensure_ascii=False) + "\n")


def _write_latency(root: Path, lines):
    p = root / "llm_latency.jsonl"
    p.write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")


def test_dashboard_aggregates_ledger_and_latency(monkeypatch, tmp_path):
    import core.memory.conversation_ledger as ledger

    hist = tmp_path / "history"
    _write_ledger(hist, "u1", "s1", [("user", "hi"), ("tool", "execute_shell ok")])
    _write_ledger(hist, "u1", "s2", [("user", "yo"), ("tool", "write_file ok")])
    monkeypatch.setattr(ledger, "HISTORY_ROOT", hist)

    now = datetime.now()
    ts = lambda m: (now - timedelta(minutes=m)).isoformat(timespec="seconds")
    _write_latency(tmp_path, [
        {"ts": ts(5), "model": "m1", "outcome": "ok", "latency_s": 1.2},
        {"ts": ts(5), "model": "m1", "outcome": "ok", "latency_s": 0.8},
        {"ts": ts(110), "model": "m1", "outcome": "fail"},
        {"ts": ts(110), "model": "m1", "outcome": "fail"},
        {"ts": ts(1500), "model": "m1", "outcome": "ok"},  # >24h 窗外, 不计
    ])
    monkeypatch.setenv("XIAOLEI_LLM_LATENCY_LOG", str(tmp_path / "llm_latency.jsonl"))

    out = ext.dashboard()
    assert out["sessions_today"] == 2
    assert out["tool_calls_24h"] == 2
    assert out["llm_calls_24h"] == {"ok": 2, "fail": 2}
    bars = out["latency_bars"]
    assert len(bars) == 2
    # 桶按 ts 升序: 更早的 ts(110) 桶在前（全 fail）, ts(5) 桶在后（全 ok）
    assert bars[0]["fail"] == 2 and bars[0]["ok"] == 0
    assert bars[1]["ok"] == 2 and bars[1]["median_ms"] == 1000  # median(1200,800)=1000ms
    # 账本/延迟坏数据静默跳过: 清掉账本根 + 延迟日志指向不存在 → 全 0 不炸
    monkeypatch.setattr(ledger, "HISTORY_ROOT", tmp_path / "nonexistent")
    monkeypatch.setenv("XIAOLEI_LLM_LATENCY_LOG", str(tmp_path / "no_such_latency.jsonl"))
    out2 = ext.dashboard()
    assert out2["sessions_today"] == 0 and out2["latency_bars"] == []
