"""回归守卫: 外层循环终态必须先定标再落账本 (persist-before-flag)。

现场 (2026-11-21 cli.py 实跑, 双 loop 坐实):
  loop abfacc77 (11-20) 与 9cd48187 (本日): 任务 1/1 完成、条件 1/1 满足，
  但账本最后一条 kind="outer_loop" 条目仍是 exit_reason=None / done 缺省 ——
  跨进程 `/goal status` 恢复后显示「进行中」，`/goal add` 还会往已完成的循环追加。

根因两层:
  1. `LoopManager.persist()` 的 meta 漏 `done` 键 → `load_loop_state` 还原恒 False;
  2. `cli/handlers/loop_handler._run_loop_iterations` 里 all_done 定标
     (`lm.done=True / lm.exit_reason="all_done"`) 发生在 `lm.persist()` 之后,
     最终快照永远滞后一步。

守卫:
  1. persist() 的 meta 必须带 done 键, load_loop_state 往返一致;
  2. 全部完成路径: _run_loop_iterations 跑完后, 账本最后一条 outer_loop
     条目 = done=True / exit_reason="all_done";
  3. 条件未满足 + 迭代耗尽路径: 账本最后一条 = done=True /
     exit_reason="max_iterations_reached"。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.memory import conversation_ledger as cl
from core.memory import loop_continuation as lc
from core.multi_agent_v2.agents.loop_manager import LoopManager
from cli.handlers import loop_handler


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    """账本根指到 tmp_path，绝不碰 ~/.xiaolei/。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def _outer_loop_entries(user_id: str, session_id: str) -> list:
    out = []
    for e in cl.session_entries(session_id, user_id):
        if e.get("kind") == "outer_loop":
            out.append(e)
    return out


def test_persist_meta_carries_done(ledger_env):
    """meta 必须带 done 键，且 load_loop_state 往返还原。"""
    lm = LoopManager("user-done", "sess-done")
    lm.start_loop(["任务A"], ["条件A"])
    lm.done = True
    lm.exit_reason = "all_done"
    lm.persist()

    state = lc.load_loop_state(lm.loop_id, "user-done")
    assert state is not None
    assert state["done"] is True, "done=True 必须落账本（旧实现 meta 漏 done 键 → 还原恒 False）"
    assert state["exit_reason"] == "all_done"

    entries = _outer_loop_entries("user-done", "sess-done")
    assert entries[-1]["meta"]["done"] is True


def test_handler_persists_final_all_done(ledger_env, monkeypatch):
    """全任务完成 + 全条件满足: 账本最后一条必须是 done=True / all_done。"""
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)

    async def fake_run_react(*, task_description: str, **kw) -> dict:
        return {
            "success": True,
            "answer": "已写报告",
            "tool_results": [
                {"success": True,
                 "result": {"data": "✅ 已写入文件: /tmp/xiaolei_regress_report.md (22 字符)"}}
            ],
        }

    # 走真实 wrapper（_build_run_react_fn 累积 tool_results 供证据检查），
    # 只把底层 run_react 换成假实现
    monkeypatch.setattr(loop_handler, "run_react", fake_run_react)

    lm = LoopManager("user-alldone", "sess-alldone")
    lm.start_loop(["写报告"], ["文件存在"])

    cli = SimpleNamespace(user_id="user-alldone", session_id="sess-alldone")
    run_react_fn = loop_handler._build_run_react_fn(cli)
    asyncio.run(loop_handler._run_loop_iterations(cli, lm, run_react_fn))

    assert lm.done is True
    assert lm.exit_reason == "all_done"
    # 账本最后一条必须反映终态（persist-before-flag 守卫）
    entries = _outer_loop_entries("user-alldone", "sess-alldone")
    assert entries, "外层循环全程未落账本条目"
    last = entries[-1]["meta"]
    assert last["done"] is True, "终态快照必须 done=True（旧实现 persist 早于定标 → 落盘仍为进行中）"
    assert last["exit_reason"] == "all_done"
    assert all(t["done"] for t in last["tasks"])
    assert all(c["satisfied"] for c in last["conditions"])


def test_handler_persists_max_iterations_exhaustion(ledger_env, monkeypatch):
    """条件无证据 + 迭代耗尽: 账本最后一条必须 done=True / max_iterations_reached。"""
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)

    lm = LoopManager("user-maxiter", "sess-maxiter")
    lm.start_loop(["写报告"], ["文件存在"], max_iterations=1)

    # success=True 但零 write_file 证据 → "文件存在" 条件判 False，永不满足
    def fake_run_react(task_desc: str) -> dict:
        return {"success": True, "answer": "口头完成了", "tool_results": []}

    cli = SimpleNamespace(user_id="user-maxiter", session_id="sess-maxiter")
    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fake_run_react))

    assert lm.done is True
    assert lm.exit_reason == "max_iterations_reached"
    entries = _outer_loop_entries("user-maxiter", "sess-maxiter")
    last = entries[-1]["meta"]
    assert last["done"] is True
    assert last["exit_reason"] == "max_iterations_reached"
