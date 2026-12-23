# tests/regress/test_regress_sessions_upsert_and_shell_retired.py
"""C10 — 停写 SQLite `sessions` upsert + sessions-JSON 壳退役 + backfill 退役。

C10 拍板（JSONL 账本 = 会话流水唯一真相源）：
  ① agent 流水不再写 SQLite sessions 表：react_core `_register_session_row`
     变 C10 墓碑（no-op，running 登记 + `reclaim_stale_running` 陈旧回收退役）、
     spawn 五个 M7 块（子代理 running/终态）与 cancel_registry M9 终态回写退役、
     session_handler `/title` 不再同步 SQLite meta（本地 title 文件为唯一真相源）。
  ② sessions-JSON 壳停写：react_core `_save_history` no-op（挂接形状保留）+
     `_load_session_history` bootstrap 变 C10 墓碑（跨回合回放走 C4 账本侧
     注入 restore_session；壳只留作老会话兼容读口）。
  ③ `sessions`/`messages` 表保留给 web 桥（ui_session_bridge 唯一写入方）
     和老会话兼容 —— API 未删。
  ④ scripts/backfill_ledger_from_db.py 退役：不再把 SQLite 回灌进 JSONL，
     老会话读口走「账本零条目 → SQLite 兜底」自洽。

守卫口径（hermetic：tmp 账本根 Path + tmp SQLite + tmp spill；无 LLM / 无网络）：
  1) `_register_session_row` 行为 no-op 返 True + tmp SQLite 无 sessions 行；
     墓碑函数体无活跃 upsert；react_core 代码（去注释）无活跃
     `reclaim_stale_running()`；
  2) spawn.py / cancel_registry.py 代码（去全行注释）零 `StandardSessionDB`
     引用（活跃 import/调用退役）；
  3) `_load_session_history` 对真壳文件 no-op（ctx 三键不沾）+ 函数体无
     `json.loads`；react_core 无 `json.dump(ctx._conversation_history`
     活跃壳写；`ctx._save_history_fn = _save_history` 挂接形状保留；
  4) `/title` 源码无 SQLite upsert，本地 title 文件写保留；
  5) backfill 退役：seed 过的 SQLite-only 会话不被抬进账本（retired_c10，
     零账本行、零 .backfilled 标记）；
  6) web 桥 + API 幸存：ui_session_bridge 仍写（upsert/record_message 在源码），
     session_db_standard API 可调用 + 头部 C10 声明。
"""
import json
import sqlite3
from pathlib import Path

import pytest

import core.memory.conversation_ledger as cl
import core.memory.session_db_standard as sdb_mod
import core.multi_agent_v2.agents.react_core as react_mod

REPO_ROOT = Path(__file__).resolve().parents[2]


def _code_without_comments(path: Path) -> str:
    """去全行注释后的代码（墓碑回滚注释里出现的 API 名不算活跃引用）。"""
    out = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        if ln.lstrip().startswith("#"):
            continue
        out.append(ln)
    return "\n".join(out)


@pytest.fixture()
def c10_env(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "hist")
    import core.paths as _paths
    monkeypatch.setattr(_paths, "data_path", lambda p: str(tmp_path / p))
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "c10.db"))
    return tmp_path


def _sessions_rows(db_path: Path, sid: str):
    if not db_path.exists():
        return []  # 库文件都没建 = 从未写过 SQLite
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT id FROM sessions WHERE id=?", (sid,)).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


# ── ① 主代理 running 登记墓碑 ────────────────────────────────────────

def test_register_session_row_tombstone_no_sessions_write(c10_env, monkeypatch):
    tmp = c10_env
    assert react_mod._register_session_row("c10sid", "任务") is True
    assert _sessions_rows(tmp / "c10.db", "c10sid") == [], \
        "C10: _register_session_row 不得写 SQLite sessions 表"
    # 空 sid 旧语义保留（调用点 6776 传非空，此处守边界）
    assert react_mod._register_session_row("", "任务") is False

    import inspect
    src = inspect.getsource(react_mod._register_session_row)
    assert "C10" in src, "墓碑必须标注 C10"
    body = src.split('"""', 2)[2]
    assert "upsert(" not in body, "墓碑函数体不得再调 upsert（回滚指引只在 docstring）"


def test_react_core_no_active_reclaim(c10_env):
    code = _code_without_comments(REPO_ROOT / "core" / "multi_agent_v2"
                                   / "agents" / "react_core.py")
    assert "reclaim_stale_running()" not in code, \
        "C10: agent 流水已无 running 行可回收, 陈旧回收必须退役（墓碑回滚注释除外）"


# ── ② 子代理流水五个 M7 块 + M9 终态 ─────────────────────────────────

def test_spawn_subagent_flow_no_sessions_upsert(c10_env):
    spawn_code = _code_without_comments(
        REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "subagent" / "spawn.py")
    assert "StandardSessionDB" not in spawn_code, \
        "C10: spawn.py 代码（去注释）不得再引用 StandardSessionDB（五个 M7 块退役）"

    cr_code = _code_without_comments(
        REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "subagent" / "cancel_registry.py")
    assert "StandardSessionDB" not in cr_code, \
        "C10: cancel_registry M9 终态 SQLite 回写退役（M6 JSON 落盘不受影响）"


# ── ③ sessions-JSON 壳停写 + bootstrap 退役 ─────────────────────────

def test_shell_bootstrap_noop_and_no_shell_write(c10_env, tmp_path):
    shell = tmp_path / "shell"
    shell.mkdir()
    sfile = shell / "oldsid.json"
    sfile.write_text(json.dumps([{"role": "user", "content": "老壳消息"}]),
                     encoding="utf-8")

    class _Ctx:
        pass

    ctx = _Ctx()
    react_mod._load_session_history(ctx, "本轮任务", str(sfile))
    assert not hasattr(ctx, "_conversation_history"), \
        "C10: bootstrap 退役后不得把壳灌进 ctx._conversation_history"
    assert not hasattr(ctx, "_prior_turn_block")
    assert not hasattr(ctx, "_turn_history_start")

    import inspect
    load_src = inspect.getsource(react_mod._load_session_history)
    load_body = load_src.split('"""', 2)[2]
    assert "C10" in load_src, "bootstrap 墓碑必须标注 C10"
    assert "json.loads" not in load_body, "墓碑函数体不得再读壳"

    # 壳停写：run_react 内不再有 json.dump(ctx._conversation_history ...) 活跃写
    code = _code_without_comments(
        REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py")
    assert "json.dump(ctx._conversation_history" not in code, \
        "C10: sessions-JSON 壳停写"
    # 挂接形状保留（_persist_run_state 取消路径经 ctx._save_history_fn 调用 no-op）
    assert "ctx._save_history_fn = _save_history" in code


# ── ④ /title 不再同步 SQLite ────────────────────────────────────────

def test_title_handler_no_sqlite_sync(c10_env):
    import inspect
    import cli.handlers.session_handler as sh_mod
    fn = sh_mod.SessionHandler.handle_title
    src = inspect.getsource(fn)
    assert "title_file.write_text" in src, "本地 title 文件（唯一真相源）必须保留"
    assert "db.upsert" not in src and "StandardSessionDB" not in src, \
        "C10: /title 不得再同步 SQLite sessions.meta_json.title"


# ── ⑤ backfill 退役 ──────────────────────────────────────────────────

def test_backfill_retired_does_not_lift(c10_env):
    from scripts.backfill_ledger_from_db import backfill_from_db
    db = c10_env / "seed.db"
    dbx = sdb_mod.StandardSessionDB(str(db))
    dbx.upsert("old1", meta={"task": "老会话一"})
    dbx.record_message("old1", "user", "给老会话一写个快排")

    stat = backfill_from_db(str(db), user_id="u")
    assert stat["status"] == "retired_c10", f"backfill 必须退役: {stat}"
    assert cl.session_entries("old1", "u") == [], "C10: 老会话不再被抬进账本"
    assert not (cl._ledger_dir("u") / ".backfilled").exists(), "退役后不得写标记"


# ── ⑥ web 桥 + API 幸存（C10 拍板第 3 项）───────────────────────────

def test_web_bridge_and_api_survive(c10_env):
    bridge = (REPO_ROOT / "core" / "ui_session_bridge.py").read_text(
        encoding="utf-8")
    assert "upsert(" in bridge and "record_message" in bridge, \
        "web 桥（ui_session_bridge）保持自己的独立写入, C10 不动"

    assert callable(sdb_mod.safe_record_message)
    assert callable(sdb_mod.StandardSessionDB.record_message)
    assert callable(sdb_mod.StandardSessionDB.get_messages)
    assert callable(sdb_mod.StandardSessionDB.upsert)

    head = (REPO_ROOT / "core" / "memory" / "session_db_standard.py").read_text(
        encoding="utf-8")[:4000]
    assert "C10" in head, "session_db_standard 头部必须声明 C10"
    assert "web 桥" in head and "老会话兼容" in head, \
        "必须声明 sessions/messages 表保留给 web 桥 + 老会话兼容"
