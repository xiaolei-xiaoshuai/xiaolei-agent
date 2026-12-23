"""回归守卫: /goal add 往已有循环追加后必须重新驱动外层循环。

现场 (2026-11-21 cli.py 实跑): `/goal add` 往已完成循环追加任务+条件后
只 `lm.persist()` 落账本，没有任何东西重跑 —— `/goal status` 显示
「已完成」但任务 1/2，追加的工作永远不执行、也不走验收审查。

修法: `handle_add` 追加后若还有未完成任务/未满足条件 → 重置
done/exit_reason、扩迭代预算（max(max_iterations, iteration+10)，
旧预算耗尽时不扩，重驱动一轮都不会跑）→ `_run_loop_iterations` 重驱动，
「追加 → 内层 ReAct → 验收审查 → 修文件」闭环。

守卫:
  1. 往 all_done 循环 /goal add 任务+条件: 重驱动跑新任务 → all_done，
     账本末条 done=True；
  2. 迭代预算耗尽 (max_iterations_reached) 后 /goal add: 预算必须扩到
     iteration+10 才真能重跑，最终 all_done 而非原地再耗尽。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.memory import conversation_ledger as cl
from core.multi_agent_v2.agents.loop_manager import LoopManager
from cli.handlers import loop_handler


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def _write_result(path: str) -> dict:
    return {
        "success": True,
        "answer": "已写",
        "tool_results": [
            {"success": True,
             "result": {"data": f"✅ 已写入文件: {path} (22 字符)"}}
        ],
    }


def _no_write_result() -> dict:
    return {"success": True, "answer": "口头完成了", "tool_results": []}


def _install_run_react(monkeypatch, maker):
    """maker() -> 假 run_react 返回；可随调用切换行为。"""

    async def fake_run_react(task_description=None, user_id=None, session_id=None, **kw):
        return maker()

    monkeypatch.setattr(loop_handler, "run_react", fake_run_react)


@pytest.fixture()
def quiet_gate(ledger_env, monkeypatch):
    """验收审查关（不碰 LLM router）+ 验证器问题不拦，只测编排本身。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "0")
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)


def test_add_redrives_completed_loop(quiet_gate, monkeypatch):
    """all_done 循环上 /goal add 任务+条件 → 重驱动跑新任务 → 仍 all_done 落账本。"""
    lm = LoopManager("user-rd1", "sess-rd1")
    lm.start_loop(["写报告"], ["文件存在"])
    cli = SimpleNamespace(user_id="user-rd1", session_id="sess-rd1", loop_manager=lm)

    _install_run_react(monkeypatch, lambda: _write_result("/tmp/xiaolei_rd1_report.md"))
    asyncio.run(loop_handler._run_loop_iterations(cli, lm, loop_handler._build_run_react_fn(cli)))
    assert lm.done and lm.exit_reason == "all_done"

    # 旧行为到此为止（只 persist 不重跑）；新行为: /goal add 触发重驱动
    calls = []

    def maker():
        calls.append(1)
        return _write_result("/tmp/xiaolei_rd1_appendix.md")

    _install_run_react(monkeypatch, maker)
    parsed = SimpleNamespace(action="「补写附录」 / 「文件存在」")
    asyncio.run(loop_handler.handle_add(parsed, cli))

    assert calls, "/goal add 后必须重跑内层 ReAct（旧实现追加完就停）"
    assert lm.done is True
    assert lm.exit_reason == "all_done"
    assert len(lm.tasks) == 2 and all(t["done"] for t in lm.tasks)
    # 重驱动前预算被扩到 iteration+10
    assert lm.max_iterations >= 2

    last = [e for e in cl.session_entries("sess-rd1", "user-rd1")
            if e.get("kind") == "outer_loop"][-1]["meta"]
    assert last["done"] is True
    assert last["exit_reason"] == "all_done"


def test_add_redrive_extends_iteration_cap(quiet_gate, monkeypatch):
    """预算耗尽 (max_iterations_reached) 后 /goal add: 不扩预算就一轮都跑不了。"""
    lm = LoopManager("user-rd2", "sess-rd2")
    lm.start_loop(["写报告"], ["文件存在"], max_iterations=1)
    cli = SimpleNamespace(user_id="user-rd2", session_id="sess-rd2", loop_manager=lm)

    # 第 1 轮零写入证据 → 「文件存在」判 False → 单轮耗尽
    _install_run_react(monkeypatch, lambda: _no_write_result())
    asyncio.run(loop_handler._run_loop_iterations(cli, lm, loop_handler._build_run_react_fn(cli)))
    assert lm.exit_reason == "max_iterations_reached"
    assert lm.iteration == 1

    # /goal add 时新任务有写入证据 → 重驱动后应 all_done（预算没扩就卡在原地）
    _install_run_react(monkeypatch, lambda: _write_result("/tmp/xiaolei_rd2_report.md"))
    parsed = SimpleNamespace(action="「写报告」 / 「文件存在」")
    asyncio.run(loop_handler.handle_add(parsed, cli))

    assert lm.done is True
    assert lm.exit_reason == "all_done", "预算未扩 → 重驱动一轮都跑不到，永远停在 max_iterations_reached"
    assert lm.max_iterations == 11, "扩法必须是 max(旧, iteration+10)"
    assert all(t["done"] for t in lm.tasks)
    assert all(c["satisfied"] for c in lm.conditions)
