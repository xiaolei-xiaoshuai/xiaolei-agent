# tests/regress/test_regress_sqlite_messages_write_retired.py
"""C9 — 停写 SQLite `messages`：agent 流水写缝全拆，流水全量进 JSONL 账本。

C8 把五个 agent 流水读口翻成 JSONL-first（零账本条目才落 SQLite 兜底）；
C9 把**写侧**停掉，让两套存储不再并行漂移（JSONL 才是唯一真相源）：

  ① react_core._sqlite_log_message → C9 墓碑（no-op 缝，签名/调用点不变，
     `require_subagent` 门控随缝保留；回滚 = 原函数体贴回）；
  ② chat_handler._try_answer_prior_work_question 短路问答 → 只写账本
     （模块内 `safe_record_message` 引用清零）；
  ③ spawn._summarize_overlong_result（M10）full_result 行退役：
     全文转 `~/.xiaolei/truncated/` 内容寻址存档（tool_result.spill_full_text）
     + 账本一条 tool 指针行（C8 读口可还原存档位置）；
     存档失败（spill 返 None / 异常）→ 原样返回全文（fail-open 旧语义不变）；
  ④ session_db_standard 头部声明：messages 停写 / sessions 元数据表保留 /
     API 未删（web 桥 ui_session_bridge 仍是 messages 唯一写入方，留后续波）。

守卫口径（hermetic：tmp 账本根 + tmp spill 目录 + tmp SQLite + 写入口 recorder
必须零调用；无 LLM / 无网络）：
  1) 墓碑源码无 safe_record_message + 行为对带会话的 ctx 直接返 False，
     写入口 recorder 零调用（旧双写实现复活会被 recorder 抓出）；
  2) chat_handler 短路问答源码无 safe_record_message、append_entry 保留；
     模块源码 safe_record_message 引用清零；
  3) M10 超长 → 前缀 + 存档路径通知；存档文件 = 全文（内容寻址）；
     账本指针行指向存档；messages 表零写；
  4) M10 spill 失败（返 None / 抛异常）→ 原样返回全文，绝不截断；
  5) M10 短结果 / 无会话 → 原样返回，不存档不落账本行；
  6) session_db_standard 头部声明停写 + sessions 保留 + web 桥唯一写入方。
"""
import inspect
from pathlib import Path

import pytest

import core.memory.conversation_ledger as cl
import core.memory.session_db_standard as sdb_mod
import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
import core.multi_agent_v2.tools.tool_result as tr_mod

REPO_ROOT = Path(__file__).resolve().parents[2]

# 5013 字符 > _RESULT_SUMMARY_THRESHOLD (5000)，触发 M10；尾部 TAIL 标记
# 用于断言「前缀之外的全文不进上下文」
_LONG = "M10 报告头。" + "A" * 5000 + "TAIL_XYZ"


@pytest.fixture()
def c9_env(tmp_path, monkeypatch):
    """tmp 账本根 + tmp spill（data_path）+ tmp SQLite + 写入口 recorder。"""
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "hist")
    import core.paths as _paths
    monkeypatch.setattr(_paths, "data_path", lambda p: str(tmp_path / p))
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "c9.db"))
    calls = []
    monkeypatch.setattr(
        sdb_mod, "safe_record_message",
        lambda *a, **k: calls.append((a, k)) or True)
    return tmp_path, calls


# ── ① react_core 墓碑 ─────────────────────────────────────────────────

def test_react_seam_tombstone_no_sqlite_write(c9_env):
    _tmp, calls = c9_env

    src = inspect.getsource(react_mod._sqlite_log_message)
    # 墓碑**函数体**不得再调 SQLite 写入口（docstring 可提及回滚指引，不算）
    body = src.split('"""', 2)[2] if '"""' in src else src
    assert "safe_record_message" not in body, "C9 墓碑函数体不得再调 SQLite 写入口"
    assert "C9" in src, "墓碑必须标注 C9"

    class _Ctx:
        _session_id = "c9seam"
        _is_subagent = True
        user_id = "u"

    # 调用点在 require_subagent=True 时（主代理门控）与 False 时都必须纯 no-op
    assert react_mod._sqlite_log_message(_Ctx(), "user", "任务") is False
    assert react_mod._sqlite_log_message(_Ctx(), "assistant", "结论") is False
    assert react_mod._sqlite_log_message(
        _Ctx(), "tool", "ok", {"tool_name": "x"}, require_subagent=True) is False
    assert calls == [], "C9: _sqlite_log_message 不得再写 SQLite messages 表"


# ── ② chat_handler 短路问答 ───────────────────────────────────────────

def test_chat_handler_shortcut_ledger_only():
    import cli.handlers.chat_handler as ch

    fn_src = inspect.getsource(ch._try_answer_prior_work_question)
    assert "append_entry" in fn_src, "短路问答必须保留账本写（C1 起）"
    assert "safe_record_message" not in inspect.getsource(ch), \
        "chat_handler 模块 safe_record_message 引用必须清零（C9 停写）"


# ── ③ M10 存档 + 账本指针行 ───────────────────────────────────────────

def test_m10_spill_and_ledger_pointer_not_sqlite(c9_env):
    tmp, calls = c9_env
    out = spawn_mod._summarize_overlong_result(
        _LONG, session_id="c9m10", user_id="u")

    # 上下文侧：前缀 + 存档/回查通知，不含前缀之外的全文
    assert "[M10 已截断]" in out
    assert _LONG[:2000] in out, "上下文侧保留正文前缀"
    assert "A" * 3000 not in out, "前缀之外的全文不得进主代理上下文"
    assert "TAIL_XYZ" not in out
    assert "read_agent_history" in out, "通知必须指 read_agent_history 回查"

    # ① 存档文件 = 全文（内容寻址，task_full_<sha1>.txt）
    spills = list((tmp / "truncated").glob("task_full_*.txt"))
    assert len(spills) == 1, f"应恰好一个存档文件: {spills}"
    assert spills[0].read_text(encoding="utf-8") == _LONG
    assert f"<{spills[0]}>" in out, "通知必须给出存档绝对路径"

    # ② 账本指针行（uid="u" 桶）
    rows = cl.session_rows_any_user("c9m10")
    assert len(rows) == 1, f"账本应恰好 1 条 M10 指针行: {rows}"
    assert "M10 全文存档" in rows[0]["content"]
    assert str(spills[0]) in rows[0]["content"]
    assert (rows[0].get("tool_data") or {}).get("tool_name") == "task"

    # ③ messages 表零写
    assert calls == [], "C9: M10 不得写 SQLite messages 表"


# ── ④ M10 存档失败 fail-open ───────────────────────────────────────────

def test_m10_spill_failure_fails_open(c9_env, monkeypatch):
    tmp, calls = c9_env

    monkeypatch.setattr(tr_mod, "spill_full_text", lambda *a, **k: None)
    assert spawn_mod._summarize_overlong_result(
        _LONG, session_id="s3", user_id="u") == _LONG, "存档失败必须原样返回全文"
    assert cl.count_session_entries_any_user("s3") == 0, "存档失败不落指针行"
    assert calls == []

    def _boom(*a, **k):
        raise RuntimeError("disk gone")
    monkeypatch.setattr(tr_mod, "spill_full_text", _boom)
    assert spawn_mod._summarize_overlong_result(
        _LONG, session_id="s3", user_id="u") == _LONG, "存档异常必须原样返回全文"


# ── ⑤ M10 未触发边界 ───────────────────────────────────────────────────

def test_m10_short_or_no_session_unchanged(c9_env):
    tmp, calls = c9_env
    short = "短结果。" * 10
    assert spawn_mod._summarize_overlong_result(
        short, session_id="s4", user_id="u") == short
    assert cl.count_session_entries_any_user("s4") == 0, "未触发不落账本行"
    assert list((tmp / "truncated").glob("*.txt")) == [], "未触发不存档"

    assert spawn_mod._summarize_overlong_result("y" * 6000, session_id="") \
        == "y" * 6000, "无会话 → 原样返回（守 M10 旧语义）"
    assert calls == []


# ── ⑥ session_db_standard 头部声明 ────────────────────────────────────

def test_session_db_header_declares_write_retired():
    src = (REPO_ROOT / "core" / "memory" / "session_db_standard.py").read_text(
        encoding="utf-8")
    head = src[:3000]
    assert "写已停（C9" in head, "头部必须声明 C9 停写"
    assert "sessions" in head and "保留" in head, "必须声明 sessions 元数据表保留"
    assert "web 桥" in head, "必须声明 web 桥（ui_session_bridge）仍是唯一写入方"
    # API 未删：兜底读口 + web 桥仍在用（模块级 safe_record_message + 类方法）
    assert callable(sdb_mod.safe_record_message)
    assert callable(sdb_mod.StandardSessionDB.record_message)
    assert callable(sdb_mod.StandardSessionDB.get_messages)
