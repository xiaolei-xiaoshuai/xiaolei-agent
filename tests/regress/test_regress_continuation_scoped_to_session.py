"""回归守卫: 续接断点必须**跟着会话走**, 不能"切进 A 却接着 B 干活"。

## 怎么发现的 (2026-10-20 真机排查)

`/switch` 切进一条被打断的会话, 说"继续上次" —— 断点快照 (`goals/*.json`) 里
**没有会话号**, `find_last_unfinished()` 永远取"全局最新"那一条:

    用户切进: '/Volumes/.../deerflow' 分析这个项目   (16:09 被打断)
    实际接上: '/Volumes/.../Creator'  你来分析一下这个项目 (15:34 的断点)

→ 用户看到的是"我切进这条, 它却去分析另一个项目"。

## 修法

1. `find_last_unfinished(task_hint)` / `build_continuation_context(task_hint)` /
   `maybe_attach_continuation(text, task_hint)` 加会话任务提示
2. 给了 hint 就**只认同一件事**的断点 (归一化后相同 / 前缀互含);
   匹配不上返回 None —— **绝不**拿别的任务的断点顶上
3. hint 为空 → 保持旧行为 (全局最新), 供 `xiaolei -c` / 全新会话续接
4. `_norm_task()` 会剥掉续跑后缀与我们拼进去的 `<之前的对话>` / `<上次已经做过的探查>`
   块, 否则"同一件事多带了几段话"就比对不上

顺带守: 工具流水要能喂给模型 (`recent_tool_actions`) —— 否则切进被打断的任务
说"继续", 模型看不到"这些已经查过了", 会把 ls/read_file 全部重跑一遍。
"""

import json
import os

import pytest

from core.memory import conversation_ledger as _cl_mod
from cli.handlers.chat_handler import _prior_conversation_block
from core.conversation_threads import recent_tool_actions
from core.memory import task_continuation as tc
from core.memory.session_db_standard import StandardSessionDB


@pytest.fixture(autouse=True)
def _hermetic_ledger(tmp_path, monkeypatch):
    """C10 翻转后 list_unfinished ① 源读账本（HISTORY_ROOT）+ runs/（XIAOLEI_STATE_DIR）。

    旧测试用 `tc._goals_dir()`（走 state_dir()，依赖 XIAOLEI_STATE_DIR env），
    但没有 monkeypatch `HISTORY_ROOT` → 生产账本被 ① 源捞进清单 → 断言失败。
    """
    monkeypatch.setattr(_cl_mod, "HISTORY_ROOT", tmp_path / "history")

TASK_A = "'/Volumes/应用及项目扩展/deerflow' 分析这个项目"
TASK_B = "'/Volumes/应用及项目扩展/Creator' 你来分析一下这个项目"


def _write_goal(saved_at: str, task: str, exit_reason: str = "middleware_kill_plan",
                files_written=None) -> str:
    d = tc._goals_dir()
    d.mkdir(parents=True, exist_ok=True)
    g = {"task": task, "exit_reason": exit_reason,
         "rounds_done": 1, "max_rounds": 10, "saved_at": saved_at,
         "files_written": files_written or [], "progress_note": ""}
    p = d / f"{abs(hash(task)) % 10**16:016x}.json"
    p.write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
    return str(p)


@pytest.fixture
def two_goals():
    """B 更新 → 旧行为 (全局最新) 会选 B。"""
    _write_goal("2026-10-20T15:34:28", TASK_B)
    _write_goal("2026-10-20T16:09:15", TASK_A)
    return TASK_A, TASK_B


# ── 1) 快照选择：跟着会话走 ──────────────────────────────────────────────

def test_without_hint_keeps_old_global_newest(two_goals):
    """`xiaolei -c` / 全新会话续接：仍然取全局最新 (旧行为不能坏)。"""
    g = tc.find_last_unfinished()
    assert g and g["task"] == TASK_A          # saved_at 最新的是 A


def test_hint_picks_its_own_goal_only():
    _write_goal("2026-10-20T15:34:28", TASK_B)
    _write_goal("2026-10-20T16:09:15", TASK_A)

    g = tc.find_last_unfinished(TASK_B)       # 切进 B 的会话

    assert g and g["task"] == TASK_B, "切进 B 却拿到了 A 的断点"


def test_hint_without_match_returns_none(two_goals):
    """匹配不上就**不接** —— 宁可当新任务, 也不能拿别的项目的断点顶上。"""
    assert tc.find_last_unfinished("帮我写个贪吃蛇游戏") is None


def test_hint_ignores_injected_context_blocks(two_goals):
    """任务描述后面跟着我们拼的上下文块时, 也要认得出是同一件事。"""
    hint = TASK_A + "\n\n<之前的对话>\n你: 继续\n</之前的对话>\n（接着它继续）"
    g = tc.find_last_unfinished(hint)
    assert g and g["task"] == TASK_A


def test_completed_goal_not_resumable(two_goals):
    _write_goal("2026-10-20T23:00:00", TASK_A, exit_reason="plan_completed")
    assert tc.find_last_unfinished(TASK_A) is None, "已完成的任务不该被当成断点"


# ── 2) 续接块 & 文本标记 ────────────────────────────────────────────────

def test_build_context_uses_scoped_goal(two_goals):
    block = tc.build_continuation_context(TASK_B)
    assert "Creator" in block and "deerflow" not in block


def test_maybe_attach_uses_hint(two_goals):
    text, attached, marker = tc.maybe_attach_continuation(
        "继续上次把报告写完", task_hint=TASK_B)

    assert attached and marker
    assert "<任务接续>" in text
    assert "Creator" in text and "deerflow" not in text, "接上了别的任务"


def test_maybe_attach_no_foreign_fallback(two_goals):
    text, attached, marker = tc.maybe_attach_continuation(
        "继续上次", task_hint="完全不相干的新任务")

    assert marker and not attached, "没有本会话的断点却挂上了别人的"
    assert "<任务接续>" not in text


# ── 3) 工具流水要喂给模型（否则"继续"= 从头重跑） ─────────────────────────

@pytest.fixture
def seeded_db():
    """写入**单例**库 (测试里已沙盒到临时目录), 因为 CLI 侧走单例。"""
    db = StandardSessionDB()
    sid = "toolhist01"
    db.upsert(sid, status="interrupted", meta={"task": TASK_A})
    db.record_message(sid, "user", TASK_A)
    db.record_message(sid, "tool", "", tool_data={
        "tool_name": "execute_shell", "success": True,
        "args": "command=cd /Volumes/应用及项目扩展/deerflow && ls -la"})
    db.record_message(sid, "tool", "", tool_data={
        "tool_name": "read_file", "success": True,
        "args": "path=/Volumes/应用及项目扩展/deerflow/README.md"})
    yield db, sid


def test_recent_tool_actions_compresses_rows(seeded_db):
    _, sid = seeded_db
    acts = recent_tool_actions(sid)

    assert any("execute_shell" in a and "deerflow && ls -la" in a for a in acts)
    assert any("read_file" in a and "README.md" in a for a in acts)


def test_prior_block_includes_tool_actions(seeded_db):
    _, sid = seeded_db
    cli = type("Cli", (), {"session_id": sid, "chat_history": []})()

    block = _prior_conversation_block(cli)

    assert "<上次已经做过的探查>" in block
    assert "deerflow && ls -la" in block
    assert "不要原样重跑" in block, "缺'别重跑'的指令"


def test_prior_block_without_tool_rows_has_no_block():
    db = StandardSessionDB()
    sid = "onlychat01"
    db.upsert(sid, status="complete", meta={"task": "闲聊"})
    db.record_message(sid, "user", "你好")
    db.record_message(sid, "assistant", "你好呀")
    cli = type("Cli", (), {"session_id": sid,
                           "chat_history": [{"role": "user", "content": "你好"},
                                            {"role": "assistant", "content": "你好呀"}]})()

    block = _prior_conversation_block(cli)

    assert "<之前的对话>" in block
    assert "<上次已经做过的探查>" not in block


def test_prior_block_tool_actions_capped(seeded_db):
    db, sid = seeded_db
    for i in range(60):
        db.record_message(sid, "tool", "", tool_data={
            "tool_name": "execute_shell", "success": True,
            "args": f"command=echo {i} " + "x" * 80})
    cli = type("Cli", (), {"session_id": sid, "chat_history": []})()

    block = _prior_conversation_block(cli)

    assert block.count("\n- ") <= 20, "工具流水没封顶 (会把上下文撑爆)"
