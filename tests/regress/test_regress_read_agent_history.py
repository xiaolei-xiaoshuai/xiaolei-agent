# tests/regress/test_regress_read_agent_history.py
"""回归: read_agent_history — M8 写入侧的读取回补 (子代理执行流水可读)。

根因: M8 把子代理 user/assistant/tool 消息 append-only 写进 SQLite messages 表,
但没有任何工具读回 — 主代理只有摘要级可见 (state/partial), 没有流水级可见
(每步干了什么)。修复: session_db_standard.get_messages/count_messages/
get_session_row 三个只读接口 + tool_registry._handle_read_agent_history
(<agent_history> 块输出, 紧邻 list_agents/wait_agent/interrupt_agent 组)。

守卫目标 (hermetic: tmp SQLite + 假 session manager, 无 LLM / 无网络):
  1) 有流水 → ok + <agent_history> 头部双源字段 + [1][2][3] 编号 + 尾注共 N 条
  2) limit 截断 → 只显示最近 limit 条, 尾注总数仍为全量
  3) 已知会话但空表 → ok + 友好提示, 不算错误
  4) detail=flow 每条截 600 字 / detail=full 截 2000 字
  5) 未知 session (无会话行/无子代理记录/无消息) → err
  6) 缺 session_id → err; detail 非法 → err
  7) 总输出 ~12000 封顶; 注册表 bound_result 不把该块砍到默认 3000
"""
import asyncio

import pytest

import core.memory.session_db_standard as sdb_mod
import core.multi_agent_v2.tools.tool_registry as tr_mod


@pytest.fixture()
def db(monkeypatch, tmp_path):
    """临时 SQLite — StandardSessionDB.__init__ 每次调用时读模块属性。

    C8 迁移（未删用例）：read_agent_history 已翻 JSONL-first（零账本条目才落
    SQLite 兜底）。把账本 root 指到不存在的 tmp 子目录 → 账本恒空 → 本文件的
    SQLite 路径断言照旧生效（hermetic，不读生产 ~/.xiaolei/history）。"""
    import core.memory.conversation_ledger as cl
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "no_ledger")
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "read_hist.db"))
    return sdb_mod.StandardSessionDB()


class _FakeSess:
    def __init__(self, state="running", phase="acting", partial=None):
        self.state = state
        self.phase = phase
        self.metadata = {"partial": partial} if partial else {}


class _FakeMgr:
    def __init__(self, sessions=None):
        self._sessions = sessions or {}

    def get(self, sid):
        return self._sessions.get(sid)


def _patch_mgr(monkeypatch, sessions=None):
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeMgr(sessions))


def _seed(db, sid, n):
    for i in range(n):
        if i % 3 == 0:
            db.record_message(sid, "user", f"流水{i:02d} 任务描述")
        elif i % 3 == 1:
            db.record_message(sid, "assistant", f"流水{i:02d} 思考结论")
        else:
            db.record_message(sid, "tool", f"[web_search] 流水{i:02d} 结果",
                              {"tool_name": "web_search", "success": True})


def _run(**args):
    return asyncio.run(tr_mod._handle_read_agent_history(args))


def test_reads_flow_with_header_and_steps(db, monkeypatch):
    """1) 有流水 → ok + 头部双源字段 + partial 行 + [1][2][3] 编号 + 尾注。"""
    sid = "flowcase01"
    _seed(db, sid, 5)
    db.upsert(sid, "error", parent_id="parent-1")
    _patch_mgr(monkeypatch, {sid: _FakeSess(
        state="error", phase="acting",
        partial={"rounds_done": 3, "phase": "acting", "error": "boom"},
    )})

    out = _run(session_id=sid)
    assert out["ok"] is True, out
    data = out["data"]
    assert data.startswith("<agent_history id=flowcase")
    assert "state=error" in data and "phase=acting" in data
    assert "status=error" in data and "parent=parent-1" in data
    assert "partial: rounds_done=3 phase=acting error=boom" in data
    assert "[1] user:" in data
    assert "[2] assistant:" in data
    assert "[3] tool[web_search]:" in data
    assert "(共 5 条, 显示最近 5 条;" in data
    assert data.endswith("</agent_history>")


def test_limit_shows_recent_tail(db, monkeypatch):
    """2) limit 截断 → 只显示最近 limit 条; 尾注总数仍为全量 10。"""
    sid = "limitcase01"
    _seed(db, sid, 10)
    _patch_mgr(monkeypatch)

    out = _run(session_id=sid, limit=3)
    assert out["ok"] is True, out
    data = out["data"]
    assert "流水00" not in data, "最老的消息不该出现 (显示最近 N 条)"
    assert "流水09" in data, "最新的消息必须出现"
    assert "(共 10 条, 显示最近 3 条;" in data
    assert data.count("\n[") == 3, f"应恰好 3 条步骤行: {data}"


def test_empty_table_known_session_friendly(db, monkeypatch):
    """3) 已知会话但空表 → ok + 友好提示, 不报错。"""
    sid = "emptycase01"
    db.upsert(sid, "running", parent_id="p1")
    _patch_mgr(monkeypatch, {sid: _FakeSess(state="running", phase="exploring")})

    out = _run(session_id=sid)
    assert out["ok"] is True, f"空表须成功返回而非报错: {out}"
    assert "该会话无流水记录" in out["data"]
    assert out["data"].startswith("<agent_history ")
    assert out["data"].endswith("</agent_history>")


def test_detail_flow_vs_full_cap(db, monkeypatch):
    """4) detail=flow 每条截 600 字 (TAIL 被切掉) / full 截 2000 字 (TAIL 保留)。"""
    sid = "detailcase01"
    db.record_message(sid, "user", "x" * 800 + "TAIL")
    _patch_mgr(monkeypatch)

    flow = _run(session_id=sid, detail="flow")
    assert flow["ok"] is True, flow
    assert "TAIL" not in flow["data"], "flow 模式 600 字截断须生效"

    full = _run(session_id=sid, detail="full")
    assert full["ok"] is True, full
    assert "TAIL" in full["data"], "full 模式 2000 字应保留 804 字正文"


def test_unknown_session_errs(db, monkeypatch):
    """5) 未知 session (无会话行/无子代理记录/无消息) → err 而非空块。"""
    _patch_mgr(monkeypatch)

    out = _run(session_id="no_such_sid")
    assert out["ok"] is False, out
    assert "未知 session_id" in out["error"]


def test_missing_or_bad_params_err(db, monkeypatch):
    """6) 缺 session_id → err; detail 非法 → err; limit 非数字 → err。"""
    _patch_mgr(monkeypatch)
    assert _run()["ok"] is False
    assert "session_id" in _run()["error"]

    sid = "paramcase01"
    _seed(db, sid, 1)
    bad = _run(session_id=sid, detail="verbose")
    assert bad["ok"] is False and "detail" in bad["error"]
    bad_limit = _run(session_id=sid, limit="abc")
    assert bad_limit["ok"] is False and "limit" in bad_limit["error"]


def test_total_cap_and_bound_result_keeps_block(db, monkeypatch):
    """7) 总输出 ~12000 封顶; 注册表 bound_result 不把该块砍到默认 3000。"""
    sid = "capcase01"
    for i in range(40):
        db.record_message(sid, "assistant", f"{i:02d}" + "y" * 700)
    _patch_mgr(monkeypatch)

    data = _run(session_id=sid)["data"]
    assert len(data) <= 12000, f"总输出须封顶 12000: {len(data)}"
    assert "输出达 12000 字符上限" in data
    assert "另有" in data and "条未显示" in data

    from core.multi_agent_v2.tools.tool_result import TOOL_OUTPUT_LIMITS, bound_result
    assert TOOL_OUTPUT_LIMITS["read_agent_history"] == 12000
    assert bound_result("read_agent_history", {"ok": True, "data": data})["data"] == data
    assert len(data) > 3000, "样本须超默认 3000, 否则测不出上限注册"
