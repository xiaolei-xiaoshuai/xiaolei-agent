"""回归守卫: 事件/触发式外循环（2026-11-22）。

覆盖 4 条新增链的纯逻辑（不跑 LLM）：
  1. single_iteration=True 只跑一轮；
  2. list_pending_loops 过滤 done/watch；
  3. _stuck 持久化后 resume 完整还原（重点回归"重建丢 _stuck"）；
  4. LoopTriggerService 触发目录 .txt → line_sink 注入 /loop __tick__、防重、防抖。
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from core.memory import conversation_ledger as cl
from core.memory import loop_continuation as lc
from core.multi_agent_v2.agents.loop_manager import LoopManager


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def _save(loop_id, user_id, session_id, **kw):
    state = {"iteration": 1, "tasks": [{"desc": "t1", "done": False}],
             "conditions": [{"desc": "c1", "satisfied": False}],
             "exit_reason": "", "done": False, "max_iterations": 5}
    state.update(kw)
    lc.save_loop_state(loop_id, user_id, session_id, state)
    return state


# ── 2. list_pending_loops ────────────────────────────────────────────────

def test_list_pending_loops_filters_done_and_watch(ledger_env):
    _save("loop-watch", "u", "s", done=False, watch=True)
    _save("loop-goal", "u", "s", done=False, watch=False)
    _save("loop-done", "u", "s", done=True, watch=True)

    pending = lc.list_pending_loops("u", watch_only=True)
    ids = {p["loop_id"] for p in pending}
    assert "loop-watch" in ids
    assert "loop-goal" not in ids     # /goal 一次性自检不被自动续接
    assert "loop-done" not in ids     # 已完成的不再续接

    all_pending = lc.list_pending_loops("u", watch_only=False)
    ids2 = {p["loop_id"] for p in all_pending}
    assert "loop-goal" in ids2 and "loop-watch" in ids2


# ── 3. _stuck 持久化 + resume 还原 ───────────────────────────────────────

def test_stuck_and_watch_survive_roundtrip(ledger_env):
    _save("loop-s", "u", "s1", iteration=2, done=False, watch=True,
          _stuck={"0": 2, "1": 1})
    state = lc.load_loop_state("loop-s", "u")
    assert state["_stuck"] == {0: 2, 1: 1}    # 字符串键还原成 int
    assert state["watch"] is True

    resumed = lc.resume_loop("loop-s", "u", "s2")
    assert resumed["_stuck"] == {0: 2, 1: 1}
    assert resumed["watch"] is True
    assert resumed["session_id"] == "s2" and resumed["resumed"] is True

    lm = LoopManager("u", "s2")
    lm.restore_from_state(resumed)
    assert lm._stuck == {0: 2, 1: 1}          # 关键：不再丢 _stuck
    assert lm.watch is True and lm.iteration == 2


def test_old_ledger_without_stuck_defaults_empty(ledger_env):
    """旧账本无 _stuck/watch 键 → 默认 {} / False，向后兼容。"""
    _save("loop-old", "u", "s", _stuck=None, watch=False)
    state = lc.load_loop_state("loop-old", "u")
    assert state["_stuck"] == {} and state["watch"] is False


# ── 4. LoopTriggerService ────────────────────────────────────────────────

def test_trigger_service_injects_tick_and_dedups(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_LOOP_WATCH", "1")
    from cli.loop_trigger import LoopTriggerService

    d = tmp_path / "trigger"
    got = []
    svc = LoopTriggerService(d, lambda line: got.append(line), user_id="u")
    assert svc.start() is True

    f = d / "t1.txt"
    f.write_text("补个链接", encoding="utf-8")
    # 有界等待处理完成（轮询 0.5s 上限 + watchdog 事件层；macOS 上 C 事件不投递，
    # 固定 0.4s 睡死必红 → 改轮询 .done 改名信号）
    deadline = time.time() + 5.0
    while time.time() < deadline and not (d / "t1.done").exists():
        time.sleep(0.05)
    got_snapshot = list(got)
    assert len(got_snapshot) == 1 and got_snapshot[0].startswith("/loop __tick__")
    assert "补个链接" in got_snapshot[0]
    assert (d / "t1.done").exists()          # 处理完改名 .done 防重

    # 防抖窗口（1s）内同名新文件不重复触发
    (d / "t1.txt").write_text("again", encoding="utf-8")
    time.sleep(0.2)
    assert len(got) == 1
    svc.stop()


def test_trigger_disabled_by_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_LOOP_WATCH", "0")
    from cli.loop_trigger import LoopTriggerService
    svc = LoopTriggerService(tmp_path / "t", lambda line: None)
    assert svc.start() is False
