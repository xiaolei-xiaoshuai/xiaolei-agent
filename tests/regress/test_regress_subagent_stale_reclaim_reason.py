# tests/regress/test_regress_subagent_stale_reclaim_reason.py
"""回归: 崩溃/超龄回收带 reclaim_reason (归因拆分)。

根因 (2026-10-09 归因): 28 样本里 10 个 "state=interrupted + 会话非终态超龄"
是环境层崩溃回收, 不是子代理真失败, 但旧实现只有 recovered_after_crash 布尔键,
归因脚本只能靠 error 字符串猜 → 与真失败混在一起。
修复: types.py _reclaim_if_stale 回收时补 metadata["reclaim_reason"]="stale_ttl",
显式标注回收原因, 归因可直接按该键分类 (不动 state/error 语义, 纯增量)。

守卫目标 (hermetic: 临时 storage 目录, 无 LLM / 无网络):
  1) 超龄 running session 回收后 metadata.reclaim_reason == "stale_ttl"
  2) 回收结果回写 JSON (reclaim_reason 落盘)
  3) 终态 session (error) 不被回收, 不带 reclaim_reason
  4) 新鲜 running session 不被误回收
"""
import json
import time

import core.multi_agent_v2.agents.subagent.types as sub_types
from core.multi_agent_v2.agents.subagent.types import (
    AgentProfile,
    SubagentSession,
)


def _write_session(storage, session):
    mgr = sub_types.SubagentSessionManager()
    mgr._storage_dir = str(storage)
    mgr._save_session(session)
    return mgr


def test_stale_reclaim_sets_reclaim_reason(tmp_path, monkeypatch):
    """1+2) 超龄 running 回收后 reclaim_reason=stale_ttl, 且落盘 JSON。"""
    storage = tmp_path / "subs"
    storage.mkdir()
    monkeypatch.setattr(sub_types.SubagentSessionManager, "_get_storage_dir",
                        lambda self: str(storage))

    stale = SubagentSession.create("p", AgentProfile.GENERAL, "崩溃任务")
    stale.state, stale.start_time = "running", time.time() - 7200
    _write_session(storage, stale)

    restored = sub_types.SubagentSessionManager()
    restored._load_sessions()

    got = restored.get(stale.session_id)
    assert got.state == "interrupted", "超龄 running 必须回收"
    assert got.metadata.get("recovered_after_crash") is True
    assert got.metadata.get("reclaim_reason") == "stale_ttl", \
        f"回收必须带 reclaim_reason=stale_ttl: {got.metadata}"
    on_disk = json.loads((storage / f"{stale.session_id}.json").read_text(encoding="utf-8"))
    assert on_disk["metadata"].get("reclaim_reason") == "stale_ttl", "reclaim_reason 必须落盘"


def test_terminal_session_not_reclaimed(tmp_path, monkeypatch):
    """3) 终态 (error) session 不被回收, 不带 reclaim_reason。"""
    storage = tmp_path / "subs"
    storage.mkdir()
    monkeypatch.setattr(sub_types.SubagentSessionManager, "_get_storage_dir",
                        lambda self: str(storage))

    dead = SubagentSession.create("p", AgentProfile.GENERAL, "已失败任务")
    dead.state, dead.start_time, dead.error = "error", time.time() - 7200, "boom"
    _write_session(storage, dead)

    restored = sub_types.SubagentSessionManager()
    restored._load_sessions()

    got = restored.get(dead.session_id)
    assert got.state == "error", "终态不得改写"
    assert got.metadata.get("reclaim_reason") is None, \
        f"终态 session 不应被回收, 无 reclaim_reason: {got.metadata}"
    assert got.metadata.get("recovered_after_crash") is None


def test_fresh_running_not_reclaimed(tmp_path, monkeypatch):
    """4) 新鲜 running session 不被误回收。"""
    storage = tmp_path / "subs"
    storage.mkdir()
    monkeypatch.setattr(sub_types.SubagentSessionManager, "_get_storage_dir",
                        lambda self: str(storage))

    fresh = SubagentSession.create("p", AgentProfile.GENERAL, "新任务")
    fresh.state, fresh.start_time = "running", time.time()
    _write_session(storage, fresh)

    restored = sub_types.SubagentSessionManager()
    restored._load_sessions()

    got = restored.get(fresh.session_id)
    assert got.state == "running", "新鲜 running 不得误回收"
    assert got.metadata.get("reclaim_reason") is None, \
        f"新鲜 session 不应被回收: {got.metadata}"
