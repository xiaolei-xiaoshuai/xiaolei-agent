# tests/regress/test_regress_m10_summary_as_message.py
"""M10 验收守卫 — 超长子代理结果 summary-as-message: 全文持久化, 上下文只留摘要+引用。

根因: 旧法只靠 types._save_session 的 result[:5000] 快照 — 主代理拿到的 output
被一砍了之, 被砍掉的细节无处可查 (全丢)。OpenCode 对策是 agent.go:535-703
summary-as-message: 全文持久化, 上下文侧只留前缀 + 可回查引用。
修复: spawn.py _summarize_overlong_result (阈值常量
_RESULT_SUMMARY_THRESHOLD=5000 / _RESULT_SUMMARY_HEAD=2000 单一来源, 文件头),
spawn.task() 在 summary 截取前调用; 存档失败/无会话 → 返回全文 (fail-open,
绝不静默丢细节)。

C9 迁移 (2026-11-17, 用例未删, 语义换防): SQLite `messages` 停写后 M10 的
full_result 行退役——全文改存 `~/.xiaolei/truncated/` 内容寻址存档
(tool_result.spill_full_text) + 账本一条 tool 指针行 (C8 读口可还原位置);
上下文侧通知改为「读存档 + read_agent_history 回查」。原「落库失败」用例
(第 3 条) 迁为「存档失败 (spill 返 None / 抛异常)」, 原名保留并注明。

验收 (2026-10-04 OpenCode 对比计划 Phase 3 M10):
"超长结果 → 上下文截断摘要 + 全文持久化可回查。"

覆盖:
1. 超长 → 返回带 "[M10 已截断]" 引用的前缀摘要; 存档文件 == 全文;
   账本指针行指向存档; messages 表零行 (C9)
2. 短结果 → 原样返回, 不存档不落账本行
3. 存档失败 (spill_full_text=None / 抛异常) → 返回全文 (fail-open)
4. 阈值边界: len==阈值原样, >阈值才触发; 无 session_id → 不静默截断

hermetic: 假 spawn_subagent + tmp_path 真 SQLite + tmp 账本根 + tmp spill
目录 (无 LLM, 不碰 ~/.xiaolei 真库)。
"""
import asyncio
import sqlite3

import pytest

import core.memory.conversation_ledger as cl
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
import core.multi_agent_v2.tools.tool_result as tr_mod
import core.memory.session_db_standard as sdb_mod

_LONG = "报告开头。" + "A" * 6000  # > _RESULT_SUMMARY_THRESHOLD


@pytest.fixture()
def tmp_db(monkeypatch, tmp_path):
    """把会话库/账本/spill 全指到 tmp。

    StandardSessionDB.__init__ 每次调用时读模块属性 SESSION_DB_PATH;
    C9 迁移: spill 走 core.paths.data_path("truncated")、账本走
    cl.HISTORY_ROOT — 一起 patch 才 hermetic。"""
    import core.paths as _paths
    monkeypatch.setattr(_paths, "data_path", lambda p: str(tmp_path / p))
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "m10_hist")
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "m10.db"))
    return tmp_path / "m10.db"


def _read_messages(db_path, sid):
    if not db_path.exists():
        return []  # 库文件都没建 = 从未落过库
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT session_id, role, content, tool_data FROM messages "
            "WHERE session_id=?", (sid,)).fetchall()
    except sqlite3.OperationalError:
        return []  # 库在但 messages 表没建 (从未触发过 StandardSessionDB)
    finally:
        conn.close()


def _fake_spawn(output_text, sid="m10_sess_1"):
    async def fake(**kw):
        return {"success": True, "session_id": sid, "state": "completed",
                "output": output_text, "artifacts_dir": ""}
    return fake


def _run(coro):
    return asyncio.run(coro)


class TestM10SummaryAsMessage:
    def test_overlong_persists_full_and_returns_summary(self, monkeypatch, tmp_db):
        """1 (C9 迁移): 超长 → 摘要+引用进上下文, 全文进 truncated/ 内容寻址
        存档 (存档文件 == 全文), 账本指针行指向存档; messages 表零行。"""
        monkeypatch.setattr(spawn_mod, "spawn_subagent", _fake_spawn(_LONG))

        out = _run(spawn_mod.task(description="M10 探针", agent="general"))
        xml = out["output"]

        assert "[M10 已截断]" in xml, f"超长结果必须带存档引用标记: {xml[:300]}"
        assert _LONG[:2000] in xml, "上下文侧保留前缀正文"
        assert "A" * 2500 not in xml, "全文不得整段进主代理上下文"

        # C9: messages 表零行 (full_result 行退役)
        assert _read_messages(tmp_db, "m10_sess_1") == []

        # 存档文件 = 全文（内容寻址 task_full_<sha1>.txt）
        spills = list(tmp_db.parent.glob("truncated/task_full_*.txt"))
        assert len(spills) == 1, f"应恰好 1 个存档文件: {spills}"
        assert spills[0].read_text(encoding="utf-8") == _LONG, \
            f"存档必须是全文 (len={len(spills[0].read_text(encoding='utf-8'))} vs {len(_LONG)})"
        assert f"<{spills[0]}>" in xml, "通知必须给出存档路径"

        # 账本指针行 (task() 默认 user_id → default_user 桶; 任意桶可扫)
        rows = cl.session_rows_any_user("m10_sess_1")
        assert len(rows) == 1, f"账本应恰好 1 条 M10 指针行: {rows}"
        assert "M10 全文存档" in rows[0]["content"]
        assert str(spills[0]) in rows[0]["content"]
        assert rows[0]["tool_data"]["tool_name"] == "task"

    def test_short_result_unchanged_no_db_row(self, monkeypatch, tmp_db):
        """2: 短结果 → 原样返回, 不存档不落账本行。"""
        short = "短结果。" * 50  # << 阈值
        monkeypatch.setattr(spawn_mod, "spawn_subagent", _fake_spawn(short))

        out = _run(spawn_mod.task(description="短探针", agent="general"))

        assert short in out["output"]
        assert "[M10 已截断]" not in out["output"]
        assert _read_messages(tmp_db, "m10_sess_1") == []
        assert cl.count_session_entries_any_user("m10_sess_1") == 0, "未触发不落账本行"
        assert list(tmp_db.parent.glob("truncated/*.txt")) == [], "未触发不存档"

    def test_spill_failure_fails_open_to_full_text(self, monkeypatch, tmp_db):
        """3 (C9 迁移, 原名 test_persist_failure_fails_open_to_full_text):
        存档失败 (spill_full_text=None / 抛异常) → 返回全文, 绝不静默截断。"""
        monkeypatch.setattr(tr_mod, "spill_full_text", lambda *a, **k: None)
        assert spawn_mod._summarize_overlong_result(_LONG, session_id="s3") == _LONG
        assert cl.count_session_entries_any_user("s3") == 0, "存档失败不落指针行"

        def boom(*a, **k):
            raise RuntimeError("disk gone")

        monkeypatch.setattr(tr_mod, "spill_full_text", boom)
        assert spawn_mod._summarize_overlong_result(_LONG, session_id="s3") == _LONG

    def test_threshold_boundary_and_missing_session(self, monkeypatch, tmp_db):
        """4: 阈值恰好 → 原样; 阈值+1 → 触发; 无 session_id → 不静默截断。"""
        at = "x" * spawn_mod._RESULT_SUMMARY_THRESHOLD
        assert spawn_mod._summarize_overlong_result(at, session_id="s4") == at

        over = "x" * (spawn_mod._RESULT_SUMMARY_THRESHOLD + 1)
        res = spawn_mod._summarize_overlong_result(over, session_id="s4")
        assert res != over and "[M10 已截断]" in res
        assert res.startswith("x" * spawn_mod._RESULT_SUMMARY_HEAD)

        # 无会话可挂 → 原样返回 (无处落库就不截)
        assert spawn_mod._summarize_overlong_result(over, session_id="") == over

    def test_reference_names_read_agent_history_tool(self, monkeypatch, tmp_db):
        """M10 引用必须点名回查工具 — 只说"按此回查"模型不知道用什么查, 指路牌等于没有。"""
        monkeypatch.setattr(spawn_mod, "spawn_subagent", _fake_spawn(_LONG))
        out = _run(spawn_mod.task(description="M10 指路探针", agent="general"))
        assert "read_agent_history" in out["output"], \
            f"M10 截断引用必须点名 read_agent_history: {out['output'][-300:]}"

    def test_task_prompt_tells_when_to_query_history(self):
        """task.txt 必须教"失败/截断去敲门" — 钥匙 (read_agent_history 工具) 早就有,
        但 task 工具描述 0 处提及, 模型没有"去查"的意愿, 残缺信息直接开跑。"""
        from core.multi_agent_v2.prompts import get_builder
        desc = get_builder().get_tool_desc("task")
        assert "read_agent_history" in desc, "task.txt 缺 read_agent_history 指路"
        assert "M10 已截断" in desc, "task.txt 缺『截断结果要先回查』纪律"
