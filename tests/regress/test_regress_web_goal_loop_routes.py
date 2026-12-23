"""回归守卫: 网页版外层循环 REST 路由 (api/routes/goal_loop.py)。

把 CLI 独享的外层循环状态机（LoopManager + loop_continuation JSONL 账本）通过薄 REST
路由暴露给网页版。本守卫钉死路由语义，不重造状态机：

  1. POST /loops          → 生成 loop_id + 落账本（kind="outer_loop"）；
  2. GET  /loops/{id}     → 全量状态（tasks/conditions/iteration/done/watch/pending/driver）；
  3. GET  /loops/{id}     → 不存在 404；
  4. POST /loops/{id}/add → 追加任务后按 _loop_budget_cap 扩预算 + 重驱动（有 pending）；
  5. POST /loops/{id}/stop→ user_stopped + done + 落账本；
  6. 单轮 tick            → run_iteration 走信任引擎 fake、条件经 verification_issue 判定、
                            全 done 则 all_done 并 persist；
  7. _get_or_restore      → 未命中内存时按 loop_id 精确从账本重建（不 list_loops()[0] 串门）。

hermetic: 账本根（cl.HISTORY_ROOT）指到 tmp；run_unified / verification_issue 全 fake，
不真调 LLM、不碰 ~/.xiaolei/。asyncio_mode=auto，直接写 async test。
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from core.memory import conversation_ledger as cl
from core.memory import loop_continuation as lc
from core.multi_agent_v2.agents import unified_agent
from core.multi_agent_v2.agents import verify_claim

from api.routes import goal_loop as gl
from api.routes.goal_loop import AddLoopReq, StartLoopReq
from fastapi import HTTPException


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_gl():
    """每测试清掉模块级注册表 / 驱动句柄，防跨用例串门。"""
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
    """账本根指到 tmp_path（对齐 test_regress_loop_continuation 的 hermetic 姿势）。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


@pytest.fixture()
def fake_run_unified(monkeypatch):
    """fake 信任引擎：固定 success=True + 一条 tool_result（跨 tick 累积证据池）。"""
    calls = []

    async def _fake(task_description, **kwargs):
        calls.append(task_description)
        return {
            "success": True,
            "answer": "ok",
            "rounds": 1,
            "tool_results": [{"tool": "execute_shell", "output": "42/42 checks passed"}],
        }

    monkeypatch.setattr(unified_agent, "run_unified", _fake)
    return calls


def _stub_verify(monkeypatch, issue):
    """fake 条件验证门：固定返回 issue（None=满足 / dict=不满足）。"""
    monkeypatch.setattr(verify_claim, "verification_issue", lambda ctx, text="": issue)


def _no_tick(monkeypatch):
    """把 _run_one_tick 换成记录器，避免 create_task 起真实 tick 干扰断言。"""
    scheduled = []

    async def _stub(lid):
        scheduled.append(lid)

    monkeypatch.setattr(gl, "_run_one_tick", _stub)
    return scheduled


# ---------------------------------------------------------------------------
# 1. create
# ---------------------------------------------------------------------------
async def test_create_loop_returns_id_and_persists(ledger_env, fake_run_unified):
    uid = gl.ui_user_id()
    resp = await gl.create_loop(StartLoopReq(task="写报告", condition="含数据", run_now=False))
    assert resp["started"] is True
    assert resp["ran_now"] is False
    lid = resp["loop_id"]
    assert lid

    # 账本必须落一条 outer_loop（load_loop_state 能取到）
    st = lc.load_loop_state(lid, uid)
    assert st is not None
    assert st["loop_id"] == lid
    assert st["done"] is False
    assert [t["desc"] for t in st["tasks"]] == ["写报告"]
    assert [c["desc"] for c in st["conditions"]] == ["含数据"]


async def test_create_loop_watch_flag_persisted(ledger_env, fake_run_unified):
    uid = gl.ui_user_id()
    resp = await gl.create_loop(StartLoopReq(task="t", watch=True, run_now=False))
    lid = resp["loop_id"]
    assert resp["watch"] is True
    st = lc.load_loop_state(lid, uid)
    assert st is not None and st["watch"] is True


async def test_create_loop_run_now_schedules_tick(ledger_env, fake_run_unified, monkeypatch):
    scheduled = _no_tick(monkeypatch)  # 拦下真实 tick，只验证 run_now 是否调度过
    resp = await gl.create_loop(StartLoopReq(task="t", run_now=True))
    assert resp["ran_now"] is True
    await asyncio.sleep(0)  # 让 create_task 调度的 stub 跑起来
    assert resp["loop_id"] in scheduled


# ---------------------------------------------------------------------------
# 2. get
# ---------------------------------------------------------------------------
async def test_get_loop_full_status(ledger_env, fake_run_unified, monkeypatch):
    monkeypatch.setenv(gl._WATCH_ENV, "on")
    scheduled = _no_tick(monkeypatch)
    resp = await gl.create_loop(StartLoopReq(task="t1", condition="c1", run_now=False))
    lid = resp["loop_id"]

    got = await gl.get_loop(lid)
    assert got["loop_id"] == lid
    assert got["iteration"] == 0
    assert got["done"] is False
    assert got["watch"] is False
    assert got["pending"] is True
    assert [t["desc"] for t in got["tasks"]] == ["t1"]
    assert [c["desc"] for c in got["conditions"]] == ["c1"]
    # driver 状态灯在 get 里也带
    assert "driver" in got and got["driver"]["enabled"] is True


async def test_get_loop_404(ledger_env, fake_run_unified):
    with pytest.raises(HTTPException) as exc:
        await gl.get_loop(uuid.uuid4().hex)
    assert exc.value.status_code == 404


async def test_list_loops_endpoint_shape(ledger_env, fake_run_unified, monkeypatch):
    scheduled = _no_tick(monkeypatch)
    a = await gl.create_loop(StartLoopReq(task="a", run_now=False))
    b = await gl.create_loop(StartLoopReq(task="b", watch=True, run_now=False))
    out = await gl.list_loops_endpoint()
    ids = [x["loop_id"] for x in out["loops"]]
    assert a["loop_id"] in ids and b["loop_id"] in ids
    assert "driver" in out


# ---------------------------------------------------------------------------
# 4. add (budget expansion + re-drive)
# ---------------------------------------------------------------------------
async def test_add_task_expands_budget_capped(ledger_env, fake_run_unified, monkeypatch):
    scheduled = _no_tick(monkeypatch)
    resp = await gl.create_loop(StartLoopReq(task="base", max_iterations=10, run_now=False))
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]

    # 模拟循环已跑到 48 轮（预算 10 早不够用），追加任务应扩预算，但受 _loop_budget_cap 封顶
    lm.iteration = 48
    await gl.add_loop(lid, AddLoopReq(task="new task"))

    # 默认 cap=50 → target = min(50, 49) = 49
    assert lm.max_iterations == 49
    # 有 pending → 重置终态 + 重新驱动
    assert lm.done is False
    await asyncio.sleep(0)  # 让 create_task 调度的 stub 跑起来
    assert scheduled == [lid]  # 追加后调度过一轮


async def test_add_task_budget_cap_env(ledger_env, fake_run_unified, monkeypatch):
    scheduled = _no_tick(monkeypatch)
    monkeypatch.setenv("XIAOLEI_LOOP_BUDGET_CAP", "20")
    resp = await gl.create_loop(StartLoopReq(task="base", max_iterations=10, run_now=False))
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]
    lm.iteration = 50
    await gl.add_loop(lid, AddLoopReq(task="x"))
    # cap=20 → target = min(20, 51) = 20（不再是 51）
    assert lm.max_iterations == 20


async def test_add_condition_no_pending_no_restart(ledger_env, fake_run_unified, monkeypatch):
    scheduled = _no_tick(monkeypatch)
    resp = await gl.create_loop(StartLoopReq(task="t", run_now=False))
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]
    # 唯一任务标记 done、无条件 → 无 pending；空 body 追加不应重驱动
    lm.tasks[0]["done"] = True
    out = await gl.add_loop(lid, AddLoopReq())
    assert out["restarted"] is False
    assert scheduled == []  # 无 pending → 没调度 tick


# ---------------------------------------------------------------------------
# 5. stop
# ---------------------------------------------------------------------------
async def test_stop_loop_user_stopped(ledger_env, fake_run_unified):
    uid = gl.ui_user_id()
    resp = await gl.create_loop(StartLoopReq(task="t", run_now=False))
    lid = resp["loop_id"]
    out = await gl.stop_loop_endpoint(lid)
    assert out["exit_reason"] == "user_stopped"
    assert out["done"] is True
    st = lc.load_loop_state(lid, uid)
    assert st["done"] is True
    assert st["exit_reason"] == "user_stopped"


async def test_stop_loop_404(ledger_env, fake_run_unified):
    with pytest.raises(HTTPException) as exc:
        await gl.stop_loop_endpoint(uuid.uuid4().hex)
    assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# 6. single tick (run_iteration + verify + recompute + persist)
# ---------------------------------------------------------------------------
async def test_tick_satisfies_condition_and_completes(
    ledger_env, fake_run_unified, monkeypatch
):
    uid = gl.ui_user_id()
    _stub_verify(monkeypatch, None)  # 条件判满足
    resp = await gl.create_loop(
        StartLoopReq(task="写报告", condition="含数据", run_now=False)
    )
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]

    await gl._run_one_tick(lid)  # 直接跑一轮（确定性，不走 create_task）

    assert lm.iteration == 1
    assert [t["done"] for t in lm.tasks] == [True]
    assert [c["satisfied"] for c in lm.conditions] == [True]
    assert lm.done is True
    assert lm.exit_reason == "all_done"
    # 账本已 persist 最新终态
    st = lc.load_loop_state(lid, uid)
    assert st["done"] is True
    assert st["iteration"] == 1
    # 信任引擎 fake 被调过
    assert fake_run_unified and fake_run_unified[0] == "写报告"


async def test_tick_condition_unsatisfied_resets_tasks_for_repair(
    ledger_env, fake_run_unified, monkeypatch
):
    _stub_verify(monkeypatch, {"kind": "verification_claim_unbacked", "message": "no evidence"})
    resp = await gl.create_loop(
        StartLoopReq(task="写报告", condition="含数据", run_now=False)
    )
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]

    await gl._run_one_tick(lid)

    # 任务 done 了，但条件未满足 → all_done=False，且修复机制把任务重置为 pending + 追加提示
    assert lm.done is False
    assert lm.conditions[0]["satisfied"] is False
    assert [t["done"] for t in lm.tasks] == [False]  # 被重置
    assert "【验收条件尚未满足，请修复交付物】" in lm.tasks[0]["desc"]
    # 迭代 +1，未撞 max_iterations(10) → 可继续下一轮
    assert lm.iteration == 1


async def test_tick_accumulates_tool_results_across_ticks(
    ledger_env, fake_run_unified, monkeypatch
):
    """跨 tick 证据池不清零（镜像 CLI _get_or_build_run_react_fn）。"""
    _stub_verify(monkeypatch, {"kind": "stale"})  # 一直不满足，逼着多跑几轮
    resp = await gl.create_loop(
        StartLoopReq(task="t", condition="c", run_now=False)
    )
    lid = resp["loop_id"]

    await gl._run_one_tick(lid)
    await gl._run_one_tick(lid)

    fn = gl._FN_CACHE[lid]
    # 两轮各贡献 1 条 tool_result → 累积 2 条（不是每轮清零）
    assert len(fn._accumulated_tool_results) == 2


async def test_tick_lock_idempotent(ledger_env, fake_run_unified):
    """同 loop 已有 tick 在飞 → 第二个 tick 直接返回，不重复推进。"""
    resp = await gl.create_loop(StartLoopReq(task="t", run_now=False))
    lid = resp["loop_id"]
    lock = gl._tick_lock(lid)

    async with lock:  # 持锁
        await gl._run_one_tick(lid)  # 内层看到 lock.locked() → 立即 return
        lm = gl._MANAGERS[lid]
        assert lm.iteration == 0  # 没推进（被锁挡住）


# ---------------------------------------------------------------------------
# 7. _get_or_restore (rebuild by exact loop_id, no list_loops()[0] stransom)
# ---------------------------------------------------------------------------
async def test_get_or_restore_rebuilds_exact_loop_not_first(ledger_env, fake_run_unified, monkeypatch):
    """清掉内存注册表模拟进程重启后，按 loop_id 精确重建，不串到最新那条。"""
    a = await gl.create_loop(StartLoopReq(task="OLD-task", run_now=False))
    b = await gl.create_loop(StartLoopReq(task="NEW-task", run_now=False))
    # b 更新（saved_at 更晚），list_loops()[0] 会是 b
    lid_a, lid_b = a["loop_id"], b["loop_id"]
    assert lid_a != lid_b

    # 模拟进程重启：内存全清，只留账本
    gl._MANAGERS.clear()
    gl._FN_CACHE.clear()

    rebuilt = gl._get_or_restore(lid_a)
    assert rebuilt is not None
    assert rebuilt.loop_id == lid_a
    assert [t["desc"] for t in rebuilt.tasks] == ["OLD-task"]  # 是 A 不是 B

    # 未知 loop_id → None（不回落 list_loops()[0]）
    assert gl._get_or_restore(uuid.uuid4().hex) is None


async def test_get_or_restore_prefers_memory(ledger_env, fake_run_unified, monkeypatch):
    """内存有就复用同一实例，不重读账本。"""
    resp = await gl.create_loop(StartLoopReq(task="t", run_now=False))
    lid = resp["loop_id"]
    lm = gl._MANAGERS[lid]
    lm.max_iterations = 99  # 内存态改了
    same = gl._get_or_restore(lid)
    assert same is lm
    assert same.max_iterations == 99


async def test_driver_status_reflects_env(ledger_env, monkeypatch):
    monkeypatch.delenv(gl._WATCH_ENV, raising=False)
    assert gl._driver_status()["enabled"] is False
    monkeypatch.setenv(gl._WATCH_ENV, "yes")
    assert gl._driver_status()["enabled"] is True
    monkeypatch.setenv(gl._INTERVAL_ENV, "7.5")
    assert gl._driver_status()["interval_s"] == 7.5
