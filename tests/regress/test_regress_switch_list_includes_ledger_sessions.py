# tests/regress/test_regress_switch_list_includes_ledger_sessions.py
"""回归守卫: /switch 列表口必须显示“仅存在于 JSONL 账本”的会话。

根因 (2026-11-18, 10:32 用户现场): 新 agent 会话只落 JSONL 账本
(C10 停了 sessions 表 upsert)，`ConversationThreadManager.session_overview()`
只读 SQLite sessions 表 → /switch 列表里看不见刚跑完的任务 →
`/switch <sid>` 也进不去 (resolve_session_id + switch_to/_get_or_load_thread
都是 SQLite-only)。

守卫目标（hermetic: tmp 账本 root + tmp SQLite，无 LLM / 无网络，不碰 ~/.xiaolei
/ ~/.xiaolei/history；每用例独立 tmp 避免 stash@{0} 脏写回污染）：
  1) session_overview(items) 里出现账本-only 会话：status="ledger"，
     label="账本会话", ledger_only=True, task/title 来自账本；
  2) ledger_only_sessions 计数正确；
  3) only_running=True 时账本-only 会话不出列表（它是 complete）；
  4) terms 关键词过滤命中账本 task / sid / title；
  5) resolve_session_id: 精确 id 命中；唯一前缀命中；前缀歧义 → None + 候选；
  6) _get_or_load_thread: 合成内存线程，task_summary 不空，status="complete"，
     且不 upsert sessions 表（C10 红线：不复活停写的 upsert）；
  7) 同 sid 既在账本又在 SQLite →列表出现一次且 ledger_only=False
     （账本补全旧会话，不重复）。

旧实现必红：SQLite-only 会将账本-only sid 视为不存在。
"""
import datetime as _dt

import pytest

import core.memory.conversation_ledger as cl
import core.memory.session_db_standard as sdb_mod
from core.conversation_threads import ConversationThreadManager


@pytest.fixture
def env(tmp_path, monkeypatch):
    """tmp 账本 root + tmp SQLite；mgr 已注入 tmp db，across 用例隔离。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "s.db"))
    db = sdb_mod.StandardSessionDB()
    mgr = ConversationThreadManager(db=db)
    return mgr


def _write_ledger(mgr, sid, uid="u1", task=None):
    cl.append_entry(uid, sid, "user", "用户原始输入：查 GitHub 上的这个项目",
                    task=task or sid, full=True)
    cl.append_entry(uid, sid, "assistant",
                    "最终回答：已完成 GitHub 查找。共命中 12 个仓库。",
                    task=task or sid, full=True)
    cl.append_entry(uid, sid, "tool", "[fetch_url] https://api.github.com/...",
                    tool="fetch_url", tool_success=True,
                    tool_args="q=xiaolei-agent", task=task or sid, full=True)


def _sid_of(items, sid):
    for it in items:
        if it.get("id") == sid:
            return it
    return None


# ── 1) 账本-only 会话并入 /switch 列表 ──


def test_session_overview_includes_ledger_only_session(env):
    sid = "aaaa1111"
    _write_ledger(env, sid, task="查 GitHub 上的这个项目（agent-label）")
    ov = env.session_overview()
    it = _sid_of(ov["items"], sid)
    assert it is not None, f"账本-only 会话 {sid} 不在 /switch 列表里"
    assert it["status"] == "ledger"
    assert it["label"] == "账本会话"
    assert it["ledger_only"] is True
    assert it["rows"] == 3
    assert "查 GitHub" in it["task"] or "查 GitHub" in it["title"]
    assert ov["ledger_only_sessions"] >= 1


def test_ledger_only_excluded_when_only_running(env):
    sid = "aaaa2222"
    _write_ledger(env, sid, task="已完成任务，状态完结")
    ov = env.session_overview(only_running=True)
    assert _sid_of(ov["items"], sid) is None, "complete 的账本-only 会话不应出 only_running"


def test_terms_filter_matches_ledger_task(env):
    _write_ledger(env, "aaaa3333", task="查 GitHub 上的这个项目")
    _write_ledger(env, "aaaa4444", task="厨房倒计时器实现")
    ov = env.session_overview(terms=["GitHub"])
    ids = [it["id"] for it in ov["items"]]
    assert "aaaa3333" in ids
    assert "aaaa4444" not in ids
    assert all(it.get("ledger_only") for it in ov["items"])


# ── 2) resolve_session_id 账本兜底 ──


def test_resolve_exact_and_unique_prefix(env):
    _write_ledger(env, "aaaa5555", task="唯一前缀会话")
    sid, cands = env.resolve_session_id("aaaa5555")
    assert sid == "aaaa5555" and cands == []
    sid, cands = env.resolve_session_id("aaaa")
    assert sid == "aaaa5555" and cands == [], "唯一前缀应直接切进"


def test_resolve_ambiguous_prefix_returns_candidates(env):
    _write_ledger(env, "aaaa6666", task="前缀歧义 A")
    _write_ledger(env, "aaaa7777", task="前缀歧义 B")
    sid, cands = env.resolve_session_id("aaaa")
    assert sid is None
    assert "aaaa6666" in cands and "aaaa7777" in cands, "歧义前缀列出候选，绝不猜"


# ── 3) _get_or_load_thread：合成内存线程，不 upsert sessions 表 ──


def test_get_or_load_thread_synthesizes_and_does_not_upsert(env):
    sid = "aaaa8888"
    _write_ledger(env, sid, task="合成线程验证")
    assert env._db.get_session_row(sid) is None, "前置：SQLite 里无该会话行"
    thread = env._get_or_load_thread(sid)
    assert thread is not None, "账本-only 会话应能合成内存线程"
    assert thread.status == "complete"
    assert thread.task_summary, "task_summary 来自账本 task 字段，不应为空"
    assert env._db.get_session_row(sid) is None, "C10 红线：不 upsert sessions 表"


# ── 4) 账本 + SQLite 同 sid 不重复 ──


def test_dual_sid_listed_once_ledger_only_false(env):
    sid = "bbbb9999"
    env._db.upsert(sid, status="complete",
                   meta={"task": "旧库任务", "task_summary": "旧库摘要"})
    # 带一条消息：空壳会话会被 session_overview 过滤掉，只有有消息的 SQLite
    # 行才会占列表位并抢先于账本条目（不重复、ledger_only 为空/非 True）。
    env._db.record_message(sid, "user", "旧库里的消息")
    _write_ledger(env, sid, task="账本任务")
    ov = env.session_overview()
    hits = [it for it in ov["items"] if it.get("id") == sid]
    assert len(hits) == 1, "同 sid 账本+SQLite 只出现一次，不重复"
    assert hits[0]["status"] == "complete"
    assert hits[0].get("ledger_only") is not True, "SQLite 行优先，不应标 ledger_only"
