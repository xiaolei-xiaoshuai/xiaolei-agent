"""回归守卫: 网页版外层循环常驻 watch 驱动 (api/routes/goal_loop.py)。

watch 型（/loop）循环的无人值守 tick 由一个**默认关**的进程内 asyncio 后台任务驱动。
对齐 CLI 红线：无人值守定时驱动默认不跑，需显式 env 打开（防无界烧 LLM）。本守卫钉死：

  1. 默认（env 未置位）→ start_watch_driver() 不建 task（_DRIVER is None，幂等、无副作用）；
  2. XIAOLEI_WEB_LOOP_WATCH=on → 建 task；stop_watch_driver() cancel + 复位标志；
  3. start 幂等（已跑不叠 task）；
  4. _run_one_tick 持锁幂等（同 loop 已有 tick 在飞 → 直接返回，不重复推进）；
  5. 驱动一拍最多推进 1 个 pending loop（防烧 LLM，其余下一拍再轮）；
  6. 预算 cap（_loop_budget_cap）在 tick 前封顶 max_iterations。

hermetic: 账本根指 tmp；list_pending_loops / _run_one_tick / asyncio.sleep 全 fake，不真调 LLM。
"""

from __future__ import annotations

import asyncio

import pytest

from core.memory import conversation_ledger as cl

from api.routes import goal_loop as gl


@pytest.fixture(autouse=True)
def _reset_gl():
    gl._MANAGERS.clear()
    gl._FN_CACHE.clear()
    gl._TICK_LOCKS.clear()
    gl._DRIVER = None
    gl._DRIVER_ON = False
    yield
    gl._MANAGERS.clear()
    gl._FN_CACHE.clear()
    gl._TICK_LOCKS.clear()
    gl._DRIVER = None
    gl._DRIVER_ON = False


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


# ---------------------------------------------------------------------------
# 1. default off
# ---------------------------------------------------------------------------
def test_driver_default_off_builds_no_task(ledger_env, monkeypatch):
    monkeypatch.delenv(gl._WATCH_ENV, raising=False)
    gl.start_watch_driver()
    assert gl._DRIVER is None
    assert gl._DRIVER_ON is False
    assert gl._driver_status()["enabled"] is False
    assert gl._driver_status()["running"] is False


# ---------------------------------------------------------------------------
# 2. on → build + stop cancels
# ---------------------------------------------------------------------------
async def test_driver_on_builds_task_and_stop_cancels(ledger_env, monkeypatch):
    monkeypatch.setenv(gl._WATCH_ENV, "on")
    gl.start_watch_driver()
    task = gl._DRIVER
    assert task is not None and isinstance(task, asyncio.Task)
    assert gl._DRIVER_ON is True
    assert gl._driver_status()["running"] is True

    gl.stop_watch_driver()
    assert gl._DRIVER is None
    assert gl._DRIVER_ON is False
    assert gl._driver_status()["running"] is False
    # cancel 已发出：task 最终被取消（给事件循环一拍处理）
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()


# ---------------------------------------------------------------------------
# 3. idempotent start
# ---------------------------------------------------------------------------
async def test_driver_start_is_idempotent(ledger_env, monkeypatch):
    monkeypatch.setenv(gl._WATCH_ENV, "on")
    gl.start_watch_driver()
    first = gl._DRIVER
    gl.start_watch_driver()  # 已跑 → 直接返回，不叠 task
    assert gl._DRIVER is first
    gl.stop_watch_driver()
    await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# 4. _run_one_tick real hold-lock skips（真实现持锁幂等；routes 文件也测过一层）
# ---------------------------------------------------------------------------
async def test_run_one_tick_real_hold_lock_skips(ledger_env, monkeypatch):
    """真实 _run_one_tick：持锁时立即返回，不推进 iteration；放锁后正常跑一轮。"""
    from api.routes.goal_loop import StartLoopReq
    from core.multi_agent_v2.agents import unified_agent

    async def _fake(task_description, **kwargs):
        return {"success": True, "answer": "ok", "tool_results": []}

    monkeypatch.setattr(unified_agent, "run_unified", _fake)

    resp = await gl.create_loop(StartLoopReq(task="t", run_now=False))
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]
    lock = gl._tick_lock(lid)
    real = gl._run_one_tick
    assert lm.iteration == 0

    async with lock:  # 外层先持锁 → 真实 tick 看到 locked → 直接 return
        await real(lid)
        assert lm.iteration == 0  # 被锁挡住，没推进

    await real(lid)  # 放锁后正常推进一轮
    assert lm.iteration == 1


# ---------------------------------------------------------------------------
# 5. driver advances at most one pending loop per beat
# ---------------------------------------------------------------------------
async def test_driver_advances_one_pending_per_beat(ledger_env, monkeypatch):
    class _StopBeats(Exception):
        pass

    async def _fake_sleep(s, *a, **k):
        raise _StopBeats()

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    l1, l2 = "loop-one", "loop-two"
    monkeypatch.setattr(
        gl, "list_pending_loops",
        lambda uid, watch_only=True: [{"loop_id": l1}, {"loop_id": l2}],
    )
    recorder = []

    async def _stub(lid):
        recorder.append(lid)

    monkeypatch.setattr(gl, "_run_one_tick", _stub)

    with pytest.raises(_StopBeats):
        await gl._driver_loop()

    # 一拍只推进第一个，然后 break → sleep（fake 抛 _StopBeats 出循环）
    assert recorder == [l1]


# ---------------------------------------------------------------------------
# 6. budget cap before tick
# ---------------------------------------------------------------------------
async def test_ensure_budget_capped_by_env(ledger_env, monkeypatch):
    from api.routes.goal_loop import StartLoopReq

    monkeypatch.setenv("XIAOLEI_LOOP_BUDGET_CAP", "30")
    resp = await gl.create_loop(StartLoopReq(task="t", run_now=False))
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]
    lm.iteration = 100  # 远超 cap
    gl._ensure_budget(lm)
    assert lm.max_iterations == 30  # cap=30 封顶，而不是 101


async def test_ensure_budget_no_cap_when_zero(ledger_env, monkeypatch):
    monkeypatch.setenv("XIAOLEI_LOOP_BUDGET_CAP", "0")  # 0=不封顶
    from api.routes.goal_loop import StartLoopReq

    resp = await gl.create_loop(StartLoopReq(task="t", run_now=False))
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]
    lm.max_iterations = 5  # 从低值起，证明 _ensure_budget 只抬不降
    lm.iteration = 7
    gl._ensure_budget(lm)
    assert lm.max_iterations == 8  # 无 cap → target = iteration+1 = 8（max(5,8)）
