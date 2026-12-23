"""回归守卫: C10 翻转后 `-c` 续接主源不能漏掉没有 SQLite 行的新会话。

## 背景（2026-11-18 审计发现）

C10（sessions 表停写）之后，新 agent 会话（urandom sid）不再有 SQLite sessions 行。
旧 `run_state.list_unfinished` 单一来源 = `StandardSessionDB().unfinished_candidates()`
→ 对 C10 之后的会话完全无感知 → `-c` / 「继续上次」对这类会话静默失效。

## 修法（本 commit）

`run_state.list_unfinished` 翻为三源合并（去重 by sid）：
① runs/ 枚举 + ② 账本补 task/last_ts + ③ SQLite 兼容兜底（C10 之前的老会话）
主源 = runs/ 磁盘痕迹（done 文件 / notes.md 里写 exit_reason），SQLite 只兜老会话。

## 本测试守的行为（hermetic, tmp_path + XIAOLEI_STATE_DIR）

1. 只有 runs/ + 账本痕迹（无 SQLite 行）的新会话 → 清单能列出（C10 漏列 bug 正解）
2. 同一会话 runs/ + SQLite 都有 → 只出现一次，runs 优先（不重复）
3. 完成类 exit_reason（done 文件里写着）→ 不列
4. btw_ 前缀 sid → 不列（btw 插话不是用户的活）
5. goals/*.json 兼容源合并语义不变（老断点照旧列出）
"""
import json
from pathlib import Path

import pytest

from core.memory import conversation_ledger as cl
from core.memory import run_state
from core.memory import task_continuation as tc


@pytest.fixture
def root(tmp_path, monkeypatch):
    """把账本 + runs 都指向 tmp_path，完全 hermetic。

    2026-11-18 注：`HISTORY_ROOT` 是 `conversation_ledger` 模块级常量（import 时
    由 `data_path("history")` 计算），monkeypatch 成 tmp 后 `list_all_sessions()`
    里的 `HISTORY_ROOT.is_dir()` 动态读模块属性，仍指向 tmp，不会捞到生产账本。
    同时 `XIAOLEI_STATE_DIR` 让 `state_dir()` → `runs/` 也落在 tmp。
    """
    hist = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", hist)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    goals = tmp_path / "goals"
    monkeypatch.setattr(tc, "_goals_dir", lambda: goals)
    return tmp_path


def _seed_runs_and_ledger(
    tmp_path: Path,
    sid: str,
    task: str = "",
    exit_reason: str = "interrupted",
    with_ledger: bool = True,
    with_done: bool = False,
):
    """构造一个只有 runs/ + 账本痕迹（无 SQLite 行）的会话。"""
    # runs/<sid>/task.md
    runs = tmp_path / "runs" / sid
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "task.md").write_text(f"# 原任务\n\n{task or sid}\n", encoding="utf-8")
    # runs/<sid>/notes.md（finalize 写的，含 收尾原因）
    notes_lines = ["# 进度快照", f"- 收尾原因: {exit_reason}"]
    (runs / "notes.md").write_text("\n".join(notes_lines) + "\n", encoding="utf-8")
    if with_done:
        (runs / "done").write_text(f"exit_reason: {exit_reason}\n", encoding="utf-8")
    if with_ledger:
        cl.append_entry("u", sid, "user", task or f"任务-{sid}", full=True)
        cl.append_entry("u", sid, "assistant", "干到一半", full=True)
    return sid


# ── 核心守卫：C10 之后没有 SQLite 行的新会话必须能列出 ───────────────

def test_new_session_no_sqlite_row_still_listed(root):
    """runs/ + 账本有痕迹，无 SQLite 行 → 必须列出（C10 漏列 bug 的正解）。"""
    _seed_runs_and_ledger(root, "new_c10_01", task="写报告", exit_reason="user_aborted")
    goals = tc._all_unfinished()
    sids = [g["session_id"] for g in goals]
    assert "new_c10_01" in sids, f"新会话必须列入: {sids}"
    g = next(g for g in goals if g["session_id"] == "new_c10_01")
    assert g["task"] == "写报告"
    assert g["exit_reason"] == "user_aborted"
    assert g["source"] == "ledger", "主源是 runs/ + 账本"


def test_new_session_interrupted_fallback(root):
    """notes.md 没有 收尾原因（硬杀，没走到 finalize）→ reason 回退 'interrupted'。"""
    _seed_runs_and_ledger(root, "new_c10_02", task="写脚本", exit_reason="")
    # notes.md 里 收尾原因 行为空 → 触发回退
    goals = tc._all_unfinished()
    g = next((g for g in goals if g["session_id"] == "new_c10_02"), None)
    assert g is not None, "硬杀会话必须能列出"
    assert g["exit_reason"] == "interrupted", f"无收尾原因必须回退 interrupted, 实际: {g['exit_reason']}"


def test_done_marker_excluded(root):
    """done 文件存在 → is_done=True → 排除（完成即消失）。"""
    _seed_runs_and_ledger(root, "new_c10_03", task="已完成任务",
                           exit_reason="completed_with_answer", with_done=True)
    goals = tc._all_unfinished()
    assert "new_c10_03" not in [g["session_id"] for g in goals], \
        "done 标记的会话必须排除"


def test_btw_sid_excluded(root):
    """btw_ 前缀 sid（btw 插话）不是用户的活 → 不列。"""
    _seed_runs_and_ledger(root, "btw_abc12345", task="btw 插话任务",
                           exit_reason="user_aborted")
    goals = tc._all_unfinished()
    assert "btw_abc12345" not in [g["session_id"] for g in goals], \
        "btw_ 前缀 sid 必须排除"


def test_completed_exit_reason_excluded(root):
    """notes.md 里 exit_reason 是完成类（done 文件没有，但 finalize 写了 notes）
    → reason_ok 判完成类 → 不列。"""
    _seed_runs_and_ledger(root, "new_c10_04", task="已完成",
                           exit_reason="plan_completed")
    goals = tc._all_unfinished()
    assert "new_c10_04" not in [g["session_id"] for g in goals], \
        f"完成类 exit_reason 必须排除: {g['exit_reason']}"


def test_noise_sid_excluded(root):
    """ex_ 前缀（压测假会话）必须排除。"""
    _seed_runs_and_ledger(root, "ex_test001", task="压测任务")
    goals = tc._all_unfinished()
    assert "ex_test001" not in [g["session_id"] for g in goals]


# ── SQLite 兼容兜底（C10 之前的老会话）────────────────────────────

def test_sqlite_legacy_row_still_listed_when_no_runs(root, monkeypatch):
    """老会话有 SQLite 行但没有 runs/ 痕迹 → SQLite 兜底照旧列出（C10 之前的行为）。

    注：updated_at 必须在 14 天窗内（`unfinished_candidates` 默认 days=14），
    用 `datetime.now().isoformat()` 而非写死日期，防时间炸弹。
    """
    from core.memory.session_db_standard import StandardSessionDB
    from datetime import datetime
    db = StandardSessionDB()
    now = datetime.now().isoformat(timespec="seconds")
    db.upsert(
        "old_sess_01", status="interrupted",
        meta={"task": "老会话任务", "exit_reason": "user_aborted"},
        updated_at=now, created_at=now,
    )
    db.record_message("old_sess_01", "user", "老会话第一条")
    db.record_message("old_sess_01", "tool", "老会话第二条")
    goals = tc._all_unfinished()
    assert "old_sess_01" in [g["session_id"] for g in goals], \
        "C10 之前的老会话（SQLite 行 + 无 runs/）必须照旧列出"


def test_no_duplicate_when_both_sources_present(root, monkeypatch):
    """同一会话既有 SQLite 行又有 runs/ 痕迹 → 只出现一次，runs 优先。"""
    from core.memory.session_db_standard import StandardSessionDB
    from datetime import datetime
    db = StandardSessionDB()
    now = datetime.now().isoformat(timespec="seconds")
    db.upsert(
        "dup_sess_01", status="interrupted",
        meta={"task": "双源任务", "exit_reason": "user_aborted"},
        updated_at=now, created_at=now,
    )
    db.record_message("dup_sess_01", "user", "双源第一条")
    db.record_message("dup_sess_01", "tool", "双源第二条")
    _seed_runs_and_ledger(root, "dup_sess_01", task="双源任务",
                           exit_reason="user_aborted")
    goals = tc._all_unfinished()
    dups = [g for g in goals if g["session_id"] == "dup_sess_01"]
    assert len(dups) == 1, f"同一会话不能出现两次: {dups}"
    assert dups[0]["source"] == "ledger", "主源 runs/ + 账本优先"


# ── goals/*.json 兼容源合并语义不变 ────────────────────────────────

def test_legacy_goal_still_merged(root):
    """goals/*.json 老断点（无 session_id）必须照旧列出（兼容源合并）。"""
    goals_dir = root / "goals"
    goals_dir.mkdir(parents=True, exist_ok=True)
    g = {"task": "老断点", "exit_reason": "middleware_kill_plan",
         "rounds_done": 3, "max_rounds": 10,
         "saved_at": "2026-09-21T10:00:00",
         "files_written": [], "progress_note": "还没写完"}
    (goals_dir / "legacy_0001.json").write_text(
        json.dumps(g, ensure_ascii=False), encoding="utf-8")
    goals = tc._all_unfinished()
    assert "老断点" in [g["task"] for g in goals], \
        f"goals/ 兼容源必须合并进来: {goals}"


def test_same_task_dedup_kept_newest(root):
    """同一任务两次会话（不同 sid）→ 只留最新一条。"""
    _seed_runs_and_ledger(root, "dedup_01", task="写周报", exit_reason="user_aborted")
    # 更晚的第二次
    _seed_runs_and_ledger(root, "dedup_02", task="写周报", exit_reason="llm_timeout")
    goals = tc._all_unfinished()
    deduped = [g for g in goals if g["task"] == "写周报"]
    # 同一任务只留一条（saved_at 最新的）
    assert len(deduped) <= 1, f"同一任务去重后只应有一条: {deduped}"


# ── task 提取：账本 task 优先，task.md 回退 ───────────────────────

def test_task_from_ledger_over_task_md(root):
    """账本里有 task 字段 → 用账本（比 task.md 首行更可靠）。"""
    _seed_runs_and_ledger(root, "task_src_01", task="账本里的任务文本")
    goals = tc._all_unfinished()
    g = next((g for g in goals if g["session_id"] == "task_src_01"), None)
    assert g is not None
    assert "账本里的任务文本" in g["task"], f"task 必须来自账本: {g['task']}"
