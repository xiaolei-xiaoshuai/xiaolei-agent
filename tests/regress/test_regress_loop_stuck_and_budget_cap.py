"""回归守卫: 外层循环三道 env 门控闸（XIAOLEI_LOOP_*）。

背景 (F6): 外层循环旧行为是「同一任务连续失败就原样重跑烧满 max_iterations」，
且 `/add` 每次 `max_iterations = max(当前, iteration+10)` 可无界续命。加三道
env 门控闸，默认实现修复但每条可单独关闭（回滚路径）：

1. 卡死检测  XIAOLEI_LOOP_STUCK_MAX  (默认 3；0/off = 关 = 旧行为)
   跟踪每个 pending 任务的连续失败次数；某任务连续 N 轮 success=False（同任务、
   不因全量重置清零）→ 轮末提前停 exit_reason="task_stuck"。
2. 墙钟上限  XIAOLEI_LOOP_WALL_CAP_S  (默认 0 = 关；设值才启用)
   外层循环开表；elapsed > cap → exit_reason="wall_cap_reached"。
3. /add 预算上限  XIAOLEI_LOOP_BUDGET_CAP  (默认 50；0 = 不封顶 = 旧行为)
   handle_add 扩预算时 min(cap, max(当前, iteration+10))（仅 cap>0）。

新 exit_reason（task_stuck / wall_cap_reached）是**增量**的，不删 all_done /
max_iterations_reached / user_stopped。

hermetic: 假 run_react_fn 不真调 LLM、不碰外网、不写 ~/.xiaolei/；账本根指到
tmp_path；env 用完由 monkeypatch 自动 unset。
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
    """账本根指到 tmp_path，绝不碰 ~/.xiaolei/。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


@pytest.fixture()
def quiet_gate(ledger_env, monkeypatch):
    """验收审查关（不碰 LLM router）+ 验证器问题不拦，只测编排本身。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "0")
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)
    return None


def _cli(user_id: str, session_id: str, lm: LoopManager) -> SimpleNamespace:
    return SimpleNamespace(user_id=user_id, session_id=session_id, loop_manager=lm)


# ---------------------------------------------------------------------------
# 闸 1: 卡死检测
# ---------------------------------------------------------------------------

def test_stuck_detection_triggers_early_stop(quiet_gate, monkeypatch):
    """XIAOLEI_LOOP_STUCK_MAX=2: 某任务永远 success=False → 2 轮后 task_stuck，
    且没烧到 max_iterations（提前停）。"""
    monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "2")
    lm = LoopManager("u-stuck", "s-stuck")
    # 无验收条件：卡死纯由任务连续失败驱动，不依赖 write 证据
    lm.start_loop(["写报告"], [], max_iterations=5)
    cli = _cli("u-stuck", "s-stuck", lm)

    async def fake(task_desc):
        return {"success": False, "answer": "", "tool_results": []}

    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fake))

    assert lm.done is True
    assert lm.exit_reason == "task_stuck", f"实得 {lm.exit_reason!r}"
    # 2 轮就停，没烧到 max_iterations=5
    assert lm.iteration < lm.max_iterations, (
        f"卡死应提前停，实跑 {lm.iteration} 轮烧到 max_iterations={lm.max_iterations}")
    assert lm.iteration == 2


def test_stuck_detection_off_runs_to_max(quiet_gate, monkeypatch):
    """XIAOLEI_LOOP_STUCK_MAX=0 (关): 同任务永远失败 → 照旧烧满 max_iterations，
    exit_reason=max_iterations_reached（旧行为回滚路径）。"""
    monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "0")
    lm = LoopManager("u-stuckoff", "s-stuckoff")
    lm.start_loop(["写报告"], [], max_iterations=3)
    cli = _cli("u-stuckoff", "s-stuckoff", lm)

    async def fake(task_desc):
        return {"success": False, "answer": "", "tool_results": []}

    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fake))

    assert lm.done is True
    assert lm.exit_reason == "max_iterations_reached", f"关闸应回旧行为，实得 {lm.exit_reason!r}"
    assert lm.iteration == 3


# ---------------------------------------------------------------------------
# 闸 2: 墙钟上限
# ---------------------------------------------------------------------------

def test_wall_cap_triggers(quiet_gate, monkeypatch):
    """XIAOLEI_LOOP_WALL_CAP_S=0.1 + 假 fn 里 sleep → 触顶 wall_cap_reached，
    没烧到 max_iterations。"""
    monkeypatch.setenv("XIAOLEI_LOOP_WALL_CAP_S", "0.1")
    # 隔离卡死闸，只看墙钟
    monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "0")
    lm = LoopManager("u-wall", "s-wall")
    # 无验收条件：墙钟触顶前任务本就失败，不依赖 write 证据
    lm.start_loop(["写报告"], [], max_iterations=10)
    cli = _cli("u-wall", "s-wall", lm)

    async def fake(task_desc):
        await asyncio.sleep(0.15)  # 单轮耗时 > 0.1 cap
        return {"success": False, "answer": "", "tool_results": []}

    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fake))

    assert lm.done is True
    assert lm.exit_reason == "wall_cap_reached", f"实得 {lm.exit_reason!r}"
    assert lm.iteration < lm.max_iterations, "墙钟触顶应提前停，未烧到 max_iterations"


def test_wall_cap_off_not_enabled(quiet_gate, monkeypatch):
    """XIAOLEI_LOOP_WALL_CAP_S=0 (默认关): 墙钟闸不启用，任务成功 → all_done。"""
    monkeypatch.setenv("XIAOLEI_LOOP_WALL_CAP_S", "0")
    monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "0")
    lm = LoopManager("u-walloff", "s-walloff")
    # 无验收条件 + 任务成功 → 正常 all_done，证明墙钟闸未启用
    lm.start_loop(["写报告"], [], max_iterations=3)
    cli = _cli("u-walloff", "s-walloff", lm)

    async def fake(task_desc):
        await asyncio.sleep(0.01)
        return {"success": True, "answer": "已写", "tool_results": [
            {"success": True,
             "result": {"data": "✅ 已写入文件: /tmp/wall_off_report.md (22 字符)"}}
        ]}

    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fake))

    assert lm.exit_reason == "all_done", f"墙钟闸关时不应触发，实得 {lm.exit_reason!r}"


# ---------------------------------------------------------------------------
# 闸 3: /add 预算上限
# ---------------------------------------------------------------------------

def _budget_setup(user_id: str, session_id: str) -> tuple:
    """搭一个已耗尽到 max_iterations=15/iteration=15 的循环，供 /add 扩预算。"""
    lm = LoopManager(user_id, session_id)
    lm.start_loop(["写报告"], ["文件存在"], max_iterations=15)
    # 模拟已跑到耗尽终态（不真跑 15 轮，直接定格状态）
    lm.iteration = 15
    lm.max_iterations = 15
    lm.done = True
    lm.exit_reason = "max_iterations_reached"
    cli = _cli(user_id, session_id, lm)
    return lm, cli


def test_budget_cap_clamps(quiet_gate, monkeypatch):
    """XIAOLEI_LOOP_BUDGET_CAP=20: /add 扩预算 max(15, 15+10=25)=25 → 钳到 ≤20。"""
    monkeypatch.setenv("XIAOLEI_LOOP_BUDGET_CAP", "20")
    monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "0")
    lm, cli = _budget_setup("u-bud", "s-bud")

    async def fake_run_react(task_description=None, user_id=None, session_id=None, **kw):
        return {"success": True, "answer": "ok", "tool_results": [
            {"success": True,
             "result": {"data": "✅ 已写入文件: /tmp/budget_cap_demo.md (5 字符)"}}
        ]}

    monkeypatch.setattr(loop_handler, "run_react", fake_run_react)
    parsed = SimpleNamespace(action="「新任务」 / 「文件存在」")
    asyncio.run(loop_handler.handle_add(parsed, cli))

    assert lm.max_iterations == 20, (
        f"预算上限 20 必须钳住 max(15,25)=25，实得 {lm.max_iterations}")


def test_budget_cap_off_unbounded(quiet_gate, monkeypatch):
    """XIAOLEI_LOOP_BUDGET_CAP=0 (关): /add 扩预算无界 → max(15, 15+10=25)=25。"""
    monkeypatch.setenv("XIAOLEI_LOOP_BUDGET_CAP", "0")
    monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "0")
    lm, cli = _budget_setup("u-budoff", "s-budoff")

    async def fake_run_react(task_description=None, user_id=None, session_id=None, **kw):
        return {"success": True, "answer": "ok", "tool_results": [
            {"success": True,
             "result": {"data": "✅ 已写入文件: /tmp/budget_off_demo.md (5 字符)"}}
        ]}

    monkeypatch.setattr(loop_handler, "run_react", fake_run_react)
    parsed = SimpleNamespace(action="「新任务」 / 「文件存在」")
    asyncio.run(loop_handler.handle_add(parsed, cli))

    assert lm.max_iterations == 25, (
        f"预算上限关时应回旧无界行为 max(15,25)=25，实得 {lm.max_iterations}")
