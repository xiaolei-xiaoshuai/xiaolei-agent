# tests/regress/test_regress_subagent_rescan_terminal.py
"""启动重扫后台子代理终态 (对标 OpenCode kv marker re-admit) 守卫。

根因: 后台子代理 (spawn_background) 的终态信号靠进程内 mailbox TRIGGER 投递;
      进程崩溃/重启后 mailbox 全丢, 主代理 wait_agent/list_agents 再也查不到
      已落盘 (~/.xiaolei/subagent_sessions/{sid}.json) 的后台任务终态。
      OpenCode 用 kv 表存 job.background/<id> marker + 启动 Job.pendingBackground()
      重扫 re-deliver (subagent-eviction.md proof 脚本实锤) — 小雷版此前缺这条机制。

修复: core/multi_agent_v2/agents/subagent/rescan.py::rescan_terminal_sessions
      扫 state_dir()/subagent_sessions/*.json, 对"已有终态"的会话 re-admit 进
      新进程 mailbox (与 _bg_run 终态信号同款 InterAgentMessage TRIGGER)。
      gate: XIAOLEI_RESCAN_SUBAGENT=0 可关 (默认开)。
      接线点: cli.py 非交互分支 / cli/enhanced_cli.py main / core/engine/system_init.py。

覆盖:
1. 终态会话 (completed) 重扫 → mailbox 命中, kind=completed
2. 终态会话 (error) 重扫 → mailbox 命中, kind=error
3. idle_timeout 重扫 → kind 归一为 error (wait_agent 不识别 idle_timeout)
4. 非终态 (running) 不重投 → mailbox 未命中 (留给崩溃回收)
5. gate 关 → gated_off, 不重投
6. 目录不存在 → 全 0, 不报错
7. 幂等: 重复调用 → mailbox 单实例 (get_mailbox 幂等)

hermetic: 不碰真 ~/.xiaolei/ (monkeypatch state_dir 指 tmp_path), 不烧 LLM。
"""
import asyncio
import json
import os

import pytest

import core.multi_agent_v2.agents.subagent.rescan as rescan_mod
from core.multi_agent_v2.agents.subagent import mailbox as mb
from core.multi_agent_v2.agents.subagent.rescan import rescan_terminal_sessions


def _peek_hit(kind_expect):
    """同步 peek 某 sid 的 mailbox 是否命中 — 避免异步 wait_mailbox_update 需 event loop。

    直接读 mailbox 内部状态 (queue 非空 / trigger set), 等价于 wait_mailbox_update
    的命中判定, 但无需 asyncio 上下文。kind 取队列末条 (wait_mailbox_update 同款语义)。
    """
    mb_obj = mb._mailboxes.get(kind_expect)
    if mb_obj is None:
        return None
    if not mb_obj._queue:
        return None
    return mb_obj._queue[-1].kind


@pytest.fixture(autouse=True)
def _clean_mailboxes(monkeypatch):
    """每个用例前清 mailbox 全局表, 防跨用例污染。"""
    monkeypatch.setattr(mb, "_mailboxes", {})
    yield
    monkeypatch.setattr(mb, "_mailboxes", {})


def _write_session(dir, sid, state, result="", error=""):
    d = dir / "subagent_sessions"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.json").write_text(
        json.dumps({
            "session_id": sid,
            "parent_session_id": "p",
            "profile": "general",
            "task_description": "t",
            "state": state,
            "result": result,
            "error": error,
            "start_time": 1.0,
            "end_time": 2.0,
            "metadata": {},
        }),
        encoding="utf-8",
    )


def test_rescan_readmits_completed(tmp_path, monkeypatch):
    _write_session(tmp_path, "s_done", "completed", result="ok")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_RESCAN_SUBAGENT", raising=False)

    out = rescan_terminal_sessions()
    assert out["rescanned"] == 1
    assert out["terminal"] == 1
    assert out["skipped"] == 0

    assert _peek_hit("s_done") == "completed"


def test_rescan_readmits_error(tmp_path, monkeypatch):
    _write_session(tmp_path, "s_err", "error", error="boom")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_RESCAN_SUBAGENT", raising=False)

    out = rescan_terminal_sessions()
    assert out["rescanned"] == 1

    assert _peek_hit("s_err") == "error"


def test_rescan_idle_timeout_kind_normalized_to_error(tmp_path, monkeypatch):
    _write_session(tmp_path, "s_idle", "idle_timeout")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_RESCAN_SUBAGENT", raising=False)

    rescan_terminal_sessions()
    # wait_agent 语义不识别 idle_timeout, 归一为 error
    assert _peek_hit("s_idle") == "error"


def test_rescan_skips_non_terminal_running(tmp_path, monkeypatch):
    _write_session(tmp_path, "s_running", "running")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_RESCAN_SUBAGENT", raising=False)

    out = rescan_terminal_sessions()
    assert out["rescanned"] == 0
    assert out["skipped"] == 1

    # 非终态不重投, mailbox 表里压根没有这个 sid
    assert "s_running" not in mb._mailboxes


def test_rescan_gate_off(tmp_path, monkeypatch):
    _write_session(tmp_path, "s_done", "completed", result="ok")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("XIAOLEI_RESCAN_SUBAGENT", "0")

    out = rescan_terminal_sessions()
    assert out.get("gated_off") is True
    assert out["rescanned"] == 0

    # gate 关时不重投, mailbox 表里没有这个 sid
    assert "s_done" not in mb._mailboxes


def test_rescan_missing_dir_no_error(tmp_path, monkeypatch):
    # 不建 subagent_sessions 目录 → 全 0, 不抛
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_RESCAN_SUBAGENT", raising=False)

    out = rescan_terminal_sessions()
    assert out["rescanned"] == 0
    assert out["terminal"] == 0
    assert out["skipped"] == 0
    assert out["errors"] == []


def test_rescan_malformed_json_skipped(tmp_path, monkeypatch):
    _write_session(tmp_path, "s_bad", "completed")
    d = tmp_path / "subagent_sessions"
    (d / "s_bad.json").write_text("{not valid json", encoding="utf-8")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_RESCAN_SUBAGENT", raising=False)

    out = rescan_terminal_sessions()
    assert out["rescanned"] == 0
    assert out["skipped"] == 1
    assert any("JSON 解析失败" in e for e in out["errors"])


def test_rescan_idempotent_single_mailbox(tmp_path, monkeypatch):
    _write_session(tmp_path, "s_done", "completed", result="ok")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_RESCAN_SUBAGENT", raising=False)

    rescan_terminal_sessions()
    rescan_terminal_sessions()  # 重复调用

    # get_mailbox 幂等 — 同一 sid 仍只有一个 Mailbox 实例
    mailboxes = list(mb._mailboxes.keys())
    assert mailboxes.count("s_done") == 1
