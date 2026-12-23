# tests/regress/test_regress_continuation_ledger_primary.py
"""C3 / JSONL 单一真相源 — 调用口 + 续接翻转 回归守卫

收敛前 `_session_messages` 顺序是 shell → SQLite → 账本（账本兜底），
`_messages_from_ledger` 用 `recent()`（全局最近再按 sid 过滤，口径偏全局）。
C3 拍板「JSONL 为唯一真相源」后翻成：

  ① 续接来源账本优先：`_session_messages` = 账本 → SQLite → shell；
     `_messages_from_ledger` 改用 `session_entries(sid, user_id)`（按会话全量，
     不是全局最近），llm_round 机器心跳剔除。
  ② 调用口：`search_history` 加 `action="session"` → `restore_session(sid, user_id)`，
     与 CLI /switch、-c 续接同源（都读 conversation_ledger），按 sid 作用域。

守卫直接打数据层 + 工具 handler（零 IO 依赖，monkeypatch 账本根到 tmp）。
"""
import asyncio

import pytest

from core.memory import conversation_ledger as cl
from core.memory import task_continuation as tc


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", r)
    return r


# ── ① 续接来源账本优先 + 按会话作用域 ────────────────────────────────

def test_messages_from_ledger_is_session_scoped(root):
    """账本主源必须按会话作用域：s1 的 _messages_from_ledger 不捞 s2 的行。"""
    cl.append_entry("u", "s1", "user", "任务一", full=True)
    cl.append_entry("u", "s1", "assistant", "一 done", full=True)
    cl.append_entry("u", "s2", "user", "任务二", full=True)
    msgs = tc._messages_from_ledger("s1", user_id="u")
    texts = [m["content"] for m in msgs]
    assert "任务一" in texts and "一 done" in texts
    assert "任务二" not in texts, "不得被全局 recent 捞串到别的会话"


def test_llm_round_rows_dropped(root):
    """llm_round 机器心跳不是对话行，账本主源里必须剔除。"""
    cl.append_entry("u", "s", "user", "q", full=True)
    cl.append_entry("u", "s", "llm_round", '{"phase":"done"}', full=True)
    cl.append_entry("u", "s", "assistant", "a", full=True)
    msgs = tc._messages_from_ledger("s", user_id="u")
    assert [m["role"] for m in msgs] == ["user", "assistant"]


def test_session_messages_ledger_primary(root, monkeypatch):
    """账本有数据时 _session_messages 必须优先于 SQLite（单一真相源）。"""
    cl.append_entry("default_user", "sx", "user", "账本里的任务", full=True)
    # SQLite 源被压空，逼出"账本优先"的真实路径
    monkeypatch.setattr(
        tc, "_messages_from_db",
        lambda *a, **k: [{"role": "user", "content": "SQLite里的任务",
                         "tool_calls": []}])
    msgs = tc._session_messages("sx")
    assert msgs and msgs[0]["content"] == "账本里的任务", "账本是单一真相源，必须优先"


def test_session_messages_ledger_empty_falls_to_sqlite(root, monkeypatch):
    """账本空的旧会话 → 回落 SQLite（顺序 ①账本→②SQLite）。"""
    monkeypatch.setattr(tc, "_messages_from_ledger", lambda *a, **k: [])
    monkeypatch.setattr(
        tc, "_messages_from_db",
        lambda *a, **k: [{"role": "user", "content": "SQLite 兜底", "tool_calls": []}])
    msgs = tc._session_messages("old")
    assert msgs and msgs[0]["content"] == "SQLite 兜底"


# ── ② 调用口 search_history action=session → restore_session ─────────

def test_search_history_action_session_returns_restore_block(root):
    from core.multi_agent_v2.tools.tool_registry import _handle_search_history
    cl.append_entry("default_user", "sx", "user", "要还原的任务", full=True)
    cl.append_entry("default_user", "sx", "assistant", "已完成交付", full=True)
    res = asyncio.run(_handle_search_history(
        {"action": "session", "session_id": "sx"}, ctx=None))
    assert res.get("ok") is True, f"action=session 应成功: {res}"
    data = res["data"]
    assert "恢复会话" in data, "必须返回 restore_session 的还原块"
    assert "要还原的任务" in data and "已完成交付" in data


def test_search_history_action_session_missing_sid_errors(root):
    from core.multi_agent_v2.tools.tool_registry import _handle_search_history
    res = asyncio.run(_handle_search_history({"action": "session"}, ctx=None))
    assert res.get("ok") is False, "无 session_id 且非续接时应报缺参错误"


def test_search_history_session_scoped_no_cross_session(root):
    """action=session 只还原指定 sid，不串别的会话。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_search_history
    cl.append_entry("default_user", "sx", "user", "只有sx的任务", full=True)
    cl.append_entry("default_user", "sy", "user", "别会话的任务", full=True)
    res = asyncio.run(_handle_search_history(
        {"action": "session", "session_id": "sx"}, ctx=None))
    data = res["data"]
    assert "只有sx的任务" in data
    assert "别会话的任务" not in data, "session 还原必须按 sid 作用域"
