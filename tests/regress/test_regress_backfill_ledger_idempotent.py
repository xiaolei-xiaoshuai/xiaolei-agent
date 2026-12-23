# tests/regress/test_regress_backfill_ledger_idempotent.py
"""C5 → C10 — backfill 幂等守卫（C10 退役后语义翻转，原 4 例全保留、逐条注明）

`scripts/backfill_ledger_from_db.py` 原把 SQLite-only 老会话抬进 JSONL 账本
（幂等：.backfilled 标记 + 按 sid 跳过）。C10 (2026-11-18) 拍板退役：SQLite
数据仅用于 web 桥（ui_session_bridge）和老会话兼容 —— 不抬账本了，老会话读口
走「账本零条目 → SQLite 兜底」自洽。本文件迁移（守卫永不删除）：

  原 ① SQLite-only 会话被抬进账本
      → test_retired_does_not_lift_sqlite_only_sessions
        （C10 迁移, 原名 test_sqlite_only_sessions_lifted: 不再抬, 零账本行）
  原 ② 重跑幂等（.backfilled 标记短路）
      → test_retired_rerun_stays_retired_no_marker
        （C10 迁移, 原名 test_rerun_short_circuits_on_marker:
         重跑仍 retired_c10, 且**不写** .backfilled 标记）
  原 ③ 无标记按 sid 跳过
      → test_retired_sid_skip_semantics_gone_no_lift
        （C10 迁移, 原名 test_existing_ledger_sid_skipped_without_marker:
         标记/跳过语义随退役消失, 任何路径都不抬）
  原 ④ dry-run 不写盘
      → test_retired_dry_run_still_zero_io
        （C10 迁移, 原名 test_dry_run_writes_nothing: 退役后一切参数零 IO）

hermetic: tmp SQLite + tmp 账本根（无 LLM / 不碰生产）。
"""
import pytest

from core.memory import conversation_ledger as cl
from core.memory.session_db_standard import StandardSessionDB

# 让脚本可 import（scripts/ 不在包里）
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.backfill_ledger_from_db import backfill_from_db


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    db = tmp_path / "sessions.db"
    return tmp_path, db


def _seed_db(db, uid="u"):
    dbx = StandardSessionDB(str(db))
    dbx.upsert("old1", meta={"task": "老会话一"})
    dbx.record_message("old1", "user", "给老会话一写个快排", )
    dbx.record_message(
        "old1", "tool", "ok",
        tool_data={"name": "execute_shell", "success": True,
                   "args": {"command": "ls"}},
    )
    dbx.upsert("old2", meta={"task": "老会话二"})
    dbx.record_message("old2", "user", "老会话二任务")
    return dbx


def test_retired_does_not_lift_sqlite_only_sessions(env):
    """C10 迁移（原名 test_sqlite_only_sessions_lifted）：SQLite-only 会话
    **不再**被抬进账本 —— backfill 退役, 老会话读口靠 SQLite 兜底自洽。"""
    tmp, db = env
    _seed_db(db)
    stat = backfill_from_db(str(db), user_id="u")
    assert stat["status"] == "retired_c10", f"C10 退役统计: {stat}"
    assert stat["sessions"] == 0 and stat["messages"] == 0
    assert cl.session_entries("old1", "u") == [], "不得抬进账本"
    assert cl.session_entries("old2", "u") == []


def test_retired_rerun_stays_retired_no_marker(env):
    """C10 迁移（原名 test_rerun_short_circuits_on_marker）：重跑仍
    retired_c10, 且退役后不写 .backfilled 标记（语义已随功能消失）。"""
    tmp, db = env
    _seed_db(db)
    assert backfill_from_db(str(db), user_id="u")["status"] == "retired_c10"
    assert backfill_from_db(str(db), user_id="u")["status"] == "retired_c10"
    assert not (cl._ledger_dir("u") / ".backfilled").exists(), \
        "退役后不得写 .backfilled 标记"
    assert cl.session_entries("old1", "u") == []


def test_retired_sid_skip_semantics_gone_no_lift(env, monkeypatch):
    """C10 迁移（原名 test_existing_ledger_sid_skipped_without_marker）：
    「已有账本条目才抬」的跳过语义随退役消失 —— 任何 sid、任何账本状态都不抬。"""
    tmp, db = env
    _seed_db(db)
    cl.append_entry("u", "old1", "user", "old1 已在账本")
    stat = backfill_from_db(str(db), user_id="u", force=True)
    assert stat["status"] == "retired_c10"
    # old1 保持既有 1 条（退役脚本零写入, 不是"跳过"）
    assert len(cl.session_entries("old1", "u")) == 1
    assert cl.session_entries("old2", "u") == [], "old2 也不得被抬"


def test_retired_dry_run_still_zero_io(env):
    """C10 迁移（原名 test_dry_run_writes_nothing）：退役后 dry-run/force/
    缺省一切参数都是纯 no-op —— 零账本写入、零标记、零 SQLite 读取。"""
    tmp, db = env
    _seed_db(db)
    for kw in ({}, {"dry_run": True}, {"force": True},
               {"dry_run": True, "force": True}):
        stat = backfill_from_db(str(db), user_id="u", **kw)
        assert stat["status"] == "retired_c10"
    assert cl.session_entries("old1", "u") == []
    assert cl.session_entries("old2", "u") == []
    assert not (cl._ledger_dir("u") / ".backfilled").exists()
