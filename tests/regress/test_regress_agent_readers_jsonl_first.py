# tests/regress/test_regress_agent_readers_jsonl_first.py
"""C8 — 五个 agent 流水读口翻 JSONL-first，SQLite 降为老会话兜底。

C1/C7 之后，JSONL 账本是单一真相源（canonical 全量 + 子代理工具行也进账本），
但 orchestrator 机械交代 / agent_peek / subagent_view / read_agent_history /
export_from_store 五个读口仍读 SQLite `messages`。C8 把五个读口统一翻成
"账本优先，账本零条目才落 SQLite 兜底"（老会话行为不变），并把账本洗成
SQLite 行形状（`session_rows_compat` / `session_rows_any_user` /
`count_session_entries_any_user`）。

守卫目标（hermetic: tmp 账本 root + tmp SQLite，无 LLM / 无网络）：
  1) session_rows_compat 行形状：tool_data 映射 / seq 1-based / llm_round 不镜像 / offset·limit
  2) session_rows_any_user 跨用户桶命中 + 未知会话 → []；count 对应
  3) read_agent_history：账本-only 会话（SQLite 零行、无会话行、无子代理记录）仍 ok + 尾注"JSONL 账本"
  4) read_agent_history：老会话（账本零条目、SQLite 有行）走 SQLite 兜底照旧
  5) export_from_store 默认库：账本优先（会话行在 SQLite、正文来自账本）
  6) export_from_store 显式 db_path：纯 SQLite 归档，账本不参与
  7) agent_peek.read_agent_lines：账本-only 会话仍渲染出流水
  8) subagent_view.print_transcript_once：账本-only 会话渲染 + 跳过第 1 条 user
  9) subagent_view.watch_subagent：起跑选账本游标（禁 SQLite get_messages 仍成）
  10) orchestrator._mechanical_failure_summary：账本-only 会话还原读/写文件
  11) 源码字面：五个读口都引用 C8 账本助手（防回退到纯 SQLite）
"""
import asyncio

import pytest

import core.memory.conversation_ledger as cl
import core.memory.session_db_standard as sdb_mod
import core.multi_agent_v2.tools.tool_registry as tr_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod


# ── fixtures ───────────────────────────────────────────────────────────

class _FakeMgr:
    """空 session manager：get 恒 None（账本-only 会话不在内存里）。"""

    def get(self, sid):
        return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    """tmp 账本 root + tmp SQLite（StandardSessionDB() 无参构造读模块属性）。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "s.db"))
    # 清掉 agent_peek 的模块级会话 id 缓存（跨用例防串味）
    import cli.agent_peek as _peek
    if hasattr(_peek._all_session_ids, "_cache"):
        del _peek._all_session_ids._cache
    return root, sdb_mod.StandardSessionDB()


def _no_live(monkeypatch):
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeMgr())


def _run(**args):
    return asyncio.run(tr_mod._handle_read_agent_history(args))


# ── 1) 行形状 ───────────────────────────────────────────────────────────

def test_rows_compat_shape_and_llm_round_excluded(env):
    _, _ = env
    uid, sid = "u1", "c8shape0001"
    cl.append_entry(uid, sid, "user", "任务原文", full=True)
    cl.append_entry(uid, sid, "assistant", "结论", full=True)
    cl.append_entry(uid, sid, "tool", "[read_file] 内容", full=True,
                   tool="read_file", tool_success=True, tool_args="/a/b.py")
    cl.append_entry(uid, sid, "llm_round", "心跳", full=True)  # 须不镜像

    rows = cl.session_rows_compat(sid, uid)
    assert [r["role"] for r in rows] == ["user", "assistant", "tool"], \
        "llm_round 机器心跳不进 SQLite 行形状"
    assert [r["seq"] for r in rows] == [1, 2, 3], "seq 是 1-based 会话内位置"

    user, _assist, tool = rows
    assert user["content"] == "任务原文" and user["tool_data"] == {}
    assert tool["tool_data"]["tool_name"] == "read_file"
    assert tool["tool_data"]["success"] is True
    assert tool["tool_data"]["args"] == "/a/b.py"

    # offset/limit 切片（seq 正序）
    tail = cl.session_rows_compat(sid, uid, limit=2, offset=1)
    assert [r["seq"] for r in tail] == [2, 3]
    # limit=None 全量
    assert len(cl.session_rows_compat(sid, uid, limit=None)) == 3


# ── 2) 跨桶 + 未知 ─────────────────────────────────────────────────────

def test_any_user_scans_buckets_and_unknown_empty(env):
    cl.append_entry("alice", "c8bucket01", "user", "A", full=True)
    cl.append_entry("bob", "c8bucket02", "assistant", "B", full=True)
    assert cl.count_session_entries_any_user("c8bucket01") == 1
    assert cl.count_session_entries_any_user("c8bucket02") == 1
    assert cl.count_session_entries_any_user("c8unknown999") == 0
    assert cl.session_rows_any_user("c8bucket01")[0]["content"] == "A"
    assert cl.session_rows_any_user("c8bucket02")[0]["content"] == "B"
    assert cl.session_rows_any_user("c8unknown999") == []


# ── 3) read_agent_history 账本-only ────────────────────────────────────

def test_read_agent_history_ledger_only(env, monkeypatch):
    _no_live(monkeypatch)
    sid = "c8ledger0001"
    cl.append_entry("u", sid, "user", "任务X", full=True)
    cl.append_entry("u", sid, "tool", "[write_file] 已写", full=True,
                    tool="write_file", tool_success=True, tool_args="/o/f.txt")

    out = _run(session_id=sid)
    assert out["ok"] is True, out
    data = out["data"]
    assert data.startswith("<agent_history ")
    assert "[1] user:" in data and "[2] tool[write_file]:" in data
    assert "JSONL 账本" in data, "尾注须说明数据源为账本"
    # 关键：SQLite 里既无会话行也无 messages 行，却能读回 → 数据只可能来自账本
    assert env[1].count_messages(sid) == 0


# ── 4) read_agent_history 老会话 SQLite 兜底 ───────────────────────────

def test_read_agent_history_sqlite_fallback_for_legacy(env, monkeypatch):
    _no_live(monkeypatch)
    sid = "c8legacy0001"
    env[1].record_message(sid, "user", "旧任务")
    env[1].record_message(sid, "assistant", "旧结论")
    env[1].upsert(sid, "completed", parent_id="p")
    # 该 sid 零账本条目 → 必须走 SQLite 兜底（老会话行为不变）
    assert cl.count_session_entries_any_user(sid) == 0

    out = _run(session_id=sid)
    assert out["ok"] is True, out
    data = out["data"]
    assert "[1] user:" in data and "[2] assistant:" in data
    assert "旧任务" in data and "旧结论" in data


# ── 5) export_from_store 默认库 JSONL-first ────────────────────────────

def test_export_from_store_default_jsonl_first(env):
    import cli.export_dialog as ed
    sid = "c8export0001"
    # 会话行落 SQLite（真实场景：session 元数据仍在 SQLite），正文走账本
    env[1].upsert(sid, "completed", meta={"title": "T"})
    cl.append_entry("u", sid, "user", "导出行", full=True)
    cl.append_entry("u", sid, "assistant", "导出结论", full=True)
    assert env[1].count_messages(sid) == 0

    outdir = str(env[0].parent / "out")
    path = ed.export_from_store(sid, output_dir=outdir)
    md = open(path, encoding="utf-8").read()
    assert "导出行" in md and "导出结论" in md, "正文须来自账本"
    assert "JSONL 账本" in md, "默认库导出须标注账本优先"


# ── 6) export_from_store 显式 db_path 纯 SQLite ────────────────────────

def test_export_from_store_explicit_db_path_pure_sqlite(env):
    import cli.export_dialog as ed
    sid = "c8sqlonly01"
    arch = str(env[0].parent / "arch.db")  # 放在 tmp_path（已存在），非 history 下
    db2 = sdb_mod.StandardSessionDB(arch)
    db2.upsert(sid, "completed")
    db2.record_message(sid, "user", "归档行")
    cl.append_entry("u", sid, "assistant", "不该出现的账本正文", full=True)

    path = ed.export_from_store(sid, output_dir=str(env[0].parent / "out2"),
                                db_path=arch)
    md = open(path, encoding="utf-8").read()
    assert "归档行" in md, "显式 db_path 走纯 SQLite"
    assert "不该出现的账本正文" not in md, "显式 db_path 不参与账本"


# ── 7) agent_peek.read_agent_lines 账本-only ──────────────────────────

def test_agent_peek_read_agent_lines_ledger_only(env, monkeypatch):
    import cli.agent_peek as peek
    _no_live(monkeypatch)
    sid = "c8peek000001"
    cl.append_entry("u", sid, "user", "peek任务", full=True)
    cl.append_entry("u", sid, "tool", "[execute_shell] ok", full=True,
                    tool="execute_shell", tool_success=True, tool_args="ls /tmp")
    assert env[1].count_messages(sid) == 0

    lines = asyncio.run(peek.read_agent_lines(sid))
    joined = "\n".join(lines)
    assert f"agent {sid[:8]}" in joined
    assert "[1] user:" in joined and "tool[execute_shell]" in joined
    assert "共 2 条" in joined, "计数须走账本"
    assert not any(ln.startswith("⚠️") for ln in lines), joined


# ── 8) subagent_view.print_transcript_once 账本-only ───────────────────

def test_subagent_view_transcript_once_ledger_only(env, monkeypatch, capsys):
    import cli.subagent_view as sv
    _no_live(monkeypatch)
    sid = "c8trans00001"
    cl.append_entry("u", sid, "user", "persona 大段", full=True)
    cl.append_entry("u", sid, "tool", "[grep] 命中行", full=True,
                    tool="grep", tool_success=True, tool_args="/x")
    assert env[1].count_messages(sid) == 0

    sv.print_transcript_once(sid)
    out = capsys.readouterr().out
    assert "persona 大段" not in out, "第 1 条 user(persona)须跳过"
    assert "grep" in out, "工具行须渲染（✓ grep: …）"
    assert "共 2 条" in out


# ── 9) subagent_view.watch_subagent 选账本游标 ────────────────────────

def test_watch_subagent_uses_ledger_cursor(env, monkeypatch, capsys):
    import cli.subagent_view as sv
    _no_live(monkeypatch)
    monkeypatch.setattr(sv, "_subagent_state", lambda sid: "completed")
    sid = "c8watch00001"
    cl.append_entry("u", sid, "user", "persona", full=True)
    cl.append_entry("u", sid, "assistant", "watch结论", full=True)
    assert env[1].count_messages(sid) == 0

    # 禁掉 SQLite get_messages：watch 若走 SQLite 兜底会炸 → 证明账本游标
    def _noget(self, *a, **k):
        raise AssertionError("watch 走了 SQLite，应为账本游标")
    monkeypatch.setattr(sdb_mod.StandardSessionDB, "get_messages", _noget)

    printed = asyncio.run(sv.watch_subagent(sid, poll=0.01, max_idle=1.0))
    out = capsys.readouterr().out
    assert printed == 1, f"user(persona) 跳过、assistant 计 1 条: {printed}"
    assert "watch结论" in out
    assert "已结束" in out


# ── 10) orchestrator 机械交代 账本-only ───────────────────────────────

def test_mechanical_failure_summary_ledger_only(env):
    from core.multi_agent_v2.orchestration import orchestrator as orch
    sid = "c8mech000001"
    cl.append_entry("u", sid, "tool", "[read_file] /tmp/data.csv 20行", full=True,
                    tool="read_file", tool_success=True, tool_args="/tmp/data.csv")
    cl.append_entry("u", sid, "tool", "[write_file] 写 /tmp/out.txt", full=True,
                    tool="write_file", tool_success=True, tool_args="/tmp/out.txt")
    assert env[1].count_messages(sid) == 0

    s = orch._mechanical_failure_summary(sid, error="超时")
    assert "/tmp/data.csv" in s, "须还原读过的文件（数据只能来自账本工具行）"
    assert "/tmp/out.txt" in s, "须还原写过的文件"
    assert "已读取/查看" in s and "已写入" in s


def test_mechanical_failure_summary_sqlite_fallback(env):
    """老会话（零账本）机械交代仍从 SQLite 还原。"""
    from core.multi_agent_v2.orchestration import orchestrator as orch
    sid = "c8mechlgl01"
    env[1].record_message(sid, "tool", "[read_file] /old/a.txt 10行",
                          {"tool_name": "read_file", "success": True,
                           "args": "/old/a.txt"})
    assert cl.count_session_entries_any_user(sid) == 0

    s = orch._mechanical_failure_summary(sid, error="超时限")
    assert "/old/a.txt" in s, "零账本老会话须落 SQLite 兜底"


# ── 11) 源码字面：五个读口都挂上 C8 账本助手（防回退）────────────────

def test_five_reader_ports_reference_ledger_helpers():
    """五读口源码都引用 C8 账本助手，且账本调用先于 SQLite get_messages
    （防有人把翻转改回纯 SQLite）。"""
    import importlib
    import inspect

    pairs = [
        ("core.multi_agent_v2.orchestration.orchestrator",
         "_mechanical_failure_summary"),
        ("cli.agent_peek", "read_agent_lines"),
        ("cli.subagent_view", "watch_subagent"),
        ("core.multi_agent_v2.tools.tool_registry",
         "_handle_read_agent_history"),
        ("cli.export_dialog", "export_from_store"),
    ]
    for mod_path, fn in pairs:
        m = importlib.import_module(mod_path)
        fn_src = inspect.getsource(getattr(m, fn))
        assert "session_rows_any_user" in fn_src or \
            "count_session_entries_any_user" in fn_src, \
            f"{mod_path}.{fn} 须引用 C8 账本助手"

    # 翻转顺序：账本助手引用在 get_messages 兜底之前
    tr = importlib.import_module("core.multi_agent_v2.tools.tool_registry")
    block = inspect.getsource(tr._handle_read_agent_history)
    assert block.index("count_session_entries_any_user") < \
        block.index("db.get_messages")
