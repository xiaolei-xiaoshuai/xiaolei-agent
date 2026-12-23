"""api/routes/goal_loop.py — 网页版外层循环（/goal 一次性 · /loop 事件触发）能力。

把 CLI 侧独享的外层循环状态机（core/.../loop_manager.LoopManager）+ JSONL 账本
（core/memory/loop_continuation）通过薄 REST 路由暴露给网页版（8001/8801），并提供一个
**默认关**的进程内常驻驱动，为 watch 型（/loop）循环逐轮 tick（对齐 CLI 红线：无人值守
的定时驱动默认不跑，需显式 env 打开）。

三层（对齐用户拍板的方案）：
  ① 路由：GET/POST /loops · /loops/{id} · /stop · /add · /tick · GET /driver；
  ② 驱动：XIAOLEI_WEB_LOOP_WATCH 门控的 asyncio 后台任务（一拍最多推进 1 个 loop，防烧 LLM）；
  ③ 前端：ui/omb 的 GoalLoopView（薄路由 + 30s 轮询，不在此文件）。

单一来源复用（不重造）：
  - 每轮内层 ReAct 走**信任引擎** run_unified（与 session_adapter._run_react_core 同路径）：
    无人值守 tick 没有人在场可审批，轻引擎（审批门）走不通，只能信任引擎；
  - 条件验证复用 verify_claim.verification_issue（core，非 cli）；
  - 状态机/持久化/三道 env 闸（_loop_stuck_max/_loop_wall_cap_s/_loop_budget_cap）全在 core。

api 模块顶层**不许 import cli**（tests/regress/test_regress_ui_command_catalog.py 的 AST 锁）；
本文件只 import core.* + fastapi + stdlib。
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.memory.loop_continuation import load_loop_state, list_loops, list_pending_loops
from core.multi_agent_v2.agents.loop_manager import LoopManager, _loop_budget_cap

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/goal-loop", tags=["goal-loop"])

# 与 session_adapter.REACT_CORE_MAX_ROUNDS 同口径（信任引擎 50 轮额度）。
REACT_CORE_MAX_ROUNDS = 50

# 驱动开关 / 间隔（默认关，对齐 CLI 红线；env 名见 _driver_enabled/_driver_interval_s）。
_WATCH_ENV = "XIAOLEI_WEB_LOOP_WATCH"
_INTERVAL_ENV = "XIAOLEI_WEB_LOOP_WATCH_INTERVAL"


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class StartLoopReq(BaseModel):
    task: str
    condition: str = ""
    watch: bool = False  # True = /loop 事件触发型；False = /goal 一次性自检
    max_iterations: int = 10
    session_id: str = ""  # 留空则新造一个（跨 tick 记忆绑定到该 session）
    run_now: bool = True  # 发起后是否立即跑一轮


class AddLoopReq(BaseModel):
    task: str = ""
    condition: str = ""


# ---------------------------------------------------------------------------
# 模块级内存态（在飞循环注册表 + fn 缓存 + tick 锁 + 驱动句柄）
# ---------------------------------------------------------------------------
_MANAGERS: Dict[str, LoopManager] = {}
_FN_CACHE: Dict[str, Any] = {}
_TICK_LOCKS: Dict[str, asyncio.Lock] = {}
_DRIVER: Optional[asyncio.Task] = None
_DRIVER_ON: bool = False


def ui_user_id() -> str:
    """账本/记忆 user_id 归口 CLI 口径（AGENT_USER_ID env / default_user，同 session_adapter._ui_user_id）。"""
    return os.environ.get("AGENT_USER_ID", "default_user")


# ---------------------------------------------------------------------------
# run_react_fn：包装信任引擎 run_unified（跨 tick 累积 tool_results 作证据池）
# ---------------------------------------------------------------------------
def _build_run_react_fn(session_id: str) -> Any:
    accum: List[Dict[str, Any]] = []

    async def run_react_fn(task_desc: str) -> dict:
        from core.multi_agent_v2.agents.unified_agent import run_unified

        try:
            result = await run_unified(
                task_desc,
                max_rounds=REACT_CORE_MAX_ROUNDS,
                mode="react",
                user_id=ui_user_id(),
                session_id=session_id,
            )
        except Exception as e:  # 单任务失败不杀整条外层循环，下一轮重试
            logger.error("外层循环任务执行失败: %s — %s", task_desc[:80], e)
            return {"success": False, "error": str(e), "answer": ""}
        if isinstance(result, dict):
            accum.extend(result.get("tool_results", []) or [])
            return result
        return {"success": bool(result), "answer": str(result)}

    # 跨 tick 复用同一实例（证据池不清零，镜像 CLI _get_or_build_run_react_fn）
    run_react_fn._accumulated_tool_results = accum  # type: ignore[attr-defined]
    return run_react_fn


def _get_or_build_fn(lm: LoopManager) -> Any:
    fn = _FN_CACHE.get(lm.loop_id)
    if fn is None:
        fn = _build_run_react_fn(lm.session_id)
        _FN_CACHE[lm.loop_id] = fn
    return fn


def _get_or_restore(loop_id: str) -> Optional[LoopManager]:
    """优先内存注册表；未命中则按 loop_id 精确从账本重建（杜绝 list_loops()[0] 串门）。"""
    lm = _MANAGERS.get(loop_id)
    if lm is not None and getattr(lm, "loop_id", None) == loop_id:
        return lm
    state = load_loop_state(loop_id, ui_user_id())
    if state is None:
        return None
    lm = LoopManager(ui_user_id(), str(state.get("session_id", "")))
    lm.restore_from_state(state)
    _MANAGERS[loop_id] = lm
    _FN_CACHE.pop(loop_id, None)  # 恢复后 session_id 可能变，重建 fn
    return lm


def _ensure_budget(lm: LoopManager) -> None:
    """tick 前确保 max_iterations 覆盖当前轮+1（_loop_budget_cap 封顶，镜像 CLI run_loop_once）。"""
    target = lm.iteration + 1
    cap = _loop_budget_cap()
    if cap > 0:
        target = min(target, cap)
    lm.max_iterations = max(lm.max_iterations, target)


# ---------------------------------------------------------------------------
# 单轮 tick（手动 /tick 与常驻驱动共用；single_iteration 语义，同 CLI 事件触发口径）
# ---------------------------------------------------------------------------
def _tick_lock(loop_id: str) -> asyncio.Lock:
    lock = _TICK_LOCKS.get(loop_id)
    if lock is None:
        lock = asyncio.Lock()
        _TICK_LOCKS[loop_id] = lock
    return lock


async def _run_one_tick(loop_id: str) -> None:
    """跑一轮：取锁 → 预算 → run_iteration → 条件验证 → 修复提示 → 重算 all_done → persist。

    异常吞掉只记 log（一轮失败不杀驱动 / 不 500 到调用方；手动 tick 也是 create_task 非阻塞）。
    """
    lock = _tick_lock(loop_id)
    if lock.locked():
        return  # 该 loop 已有 tick 在飞，跳过（手动按钮并发保护 + 驱动一拍一个的前提）
    async with lock:
        lm = _get_or_restore(loop_id)
        if lm is None or lm.done:
            return
        _ensure_budget(lm)
        fn = _get_or_build_fn(lm)
        try:
            await lm.run_iteration(fn)
        except Exception as e:  # 一轮异常不应拖死驱动，记 log 继续
            logger.warning("外层循环 tick 异常 (loop=%s): %s", loop_id, e)
            return

        # 条件验证（全部任务 done 才有意义）：verification_issue 无问题 → 标记满足。
        from core.multi_agent_v2.agents.verify_claim import verification_issue

        tool_results = list(getattr(fn, "_accumulated_tool_results", []) or [])
        tasks_done = sum(1 for t in lm.tasks if t["done"])
        tasks_total = len(lm.tasks)
        if tasks_done == tasks_total and tasks_total > 0:
            for c in lm.conditions:
                if c.get("satisfied"):
                    continue
                mini_ctx = SimpleNamespace(
                    tool_results=tool_results,
                    task_description=str(c.get("desc", "") or ""),
                    final_answer="",
                    _written_files=None,
                    task_progress=None,
                )
                try:
                    issue = verification_issue(mini_ctx, "")
                except Exception:
                    issue = {"kind": "verify_error", "message": "verify_claim raised"}
                if issue is None:
                    c["satisfied"] = True

            # 修复机制（移植 CLI）：任务全 done 但仍有未满足条件 → 重置任务为 pending，
            # 把未满足条件作修复提示追加到任务描述，让下一轮 LLM 知道要修什么（不空转）。
            unsatisfied = [c for c in lm.conditions if not c.get("satisfied")]
            if unsatisfied and not lm.done:
                for t in lm.tasks:
                    t["done"] = False
                hint = "\n\n【验收条件尚未满足，请修复交付物】\n" + "\n".join(
                    f"- {c.get('desc', '')}" for c in unsatisfied
                )
                for t in lm.tasks:
                    if "【验收条件尚未满足，请修复交付物】" not in t["desc"]:
                        t["desc"] = t["desc"] + hint

        # 重算 all_done（all_done 定标必须在 persist 之前，账本是跨进程真相源）。
        tasks_done = sum(1 for t in lm.tasks if t["done"])
        conditions_sat = sum(1 for c in lm.conditions if c.get("satisfied"))
        conditions_total = len(lm.conditions)
        all_done = (tasks_done == tasks_total) and (conditions_sat == conditions_total)
        if all_done:
            lm.done = True
            lm.exit_reason = "all_done"

        lm.persist()


# ---------------------------------------------------------------------------
# 常驻驱动（默认关；XIAOLEI_WEB_LOOP_WATCH 打开）
# ---------------------------------------------------------------------------
def _driver_enabled() -> bool:
    return (os.environ.get(_WATCH_ENV, "") or "").strip().lower() in ("on", "1", "true", "yes")


def _driver_interval_s() -> float:
    raw = (os.environ.get(_INTERVAL_ENV, "") or "").strip()
    try:
        v = float(raw)
        return v if v > 0 else 60.0
    except ValueError:
        return 60.0


def _driver_status() -> Dict[str, Any]:
    return {
        "enabled": _driver_enabled(),
        "running": bool(_DRIVER is not None and not _DRIVER.done()),
        "on": _DRIVER_ON,
        "env": _WATCH_ENV,
        "interval_s": _driver_interval_s(),
    }


def start_watch_driver() -> None:
    """lifespan 启动段调用。默认（env 未置位）不建 task，直接返回（幂等、无副作用）。"""
    global _DRIVER, _DRIVER_ON
    if _DRIVER is not None and not _DRIVER.done():
        return  # 已跑
    if not _driver_enabled():
        logger.info("外层循环 watch 驱动未开（%s 未置位），跳过常驻 tick", _WATCH_ENV)
        return
    _DRIVER_ON = True
    _DRIVER = asyncio.create_task(_driver_loop())
    logger.info("外层循环 watch 驱动已启动（间隔 %.0fs）", _driver_interval_s())


def stop_watch_driver() -> None:
    """lifespan 关停段调用。cancel 驱动 task；_MANAGERS 保留（账本仍是真相源）。"""
    global _DRIVER, _DRIVER_ON
    task = _DRIVER
    _DRIVER = None
    _DRIVER_ON = False
    if task is not None and not task.done():
        task.cancel()


async def _driver_loop() -> None:
    interval = _driver_interval_s()
    logger.info("watch 驱动循环开始（interval=%.0fs）", interval)
    try:
        while True:
            try:
                pending = list_pending_loops(ui_user_id(), watch_only=True)
                # 一拍最多推进 1 个 loop（防烧 LLM；其余下一拍再轮）
                for lp in pending:
                    lid = str(lp.get("loop_id", ""))
                    if not lid or _tick_lock(lid).locked():
                        continue
                    await _run_one_tick(lid)
                    break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("watch 驱动一拍异常: %s", e)
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info("watch 驱动循环已取消")
        raise


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
@router.get("/loops")
async def list_loops_endpoint() -> dict:
    """面板首屏：全部循环（新→旧）+ 驱动状态灯。在飞 loop 附带任务/条件明细。"""
    base = list_loops(ui_user_id())
    enriched = []
    for lp in base:
        lid = str(lp.get("loop_id", ""))
        lm = _MANAGERS.get(lid)
        st = lm.get_status() if lm is not None else None
        row = {
            **lp,
            "tasks": st["tasks"] if st else [],
            "conditions": st["conditions"] if st else [],
            "max_iterations": (st.get("max_iterations") if st else lp.get("iteration", 0)),
            "watch": bool(lp.get("watch", False)),
        }
        enriched.append(row)
    return {"loops": enriched, "driver": _driver_status()}


@router.get("/loops/{loop_id}")
async def get_loop(loop_id: str) -> dict:
    lm = _get_or_restore(loop_id)
    if lm is None:
        raise HTTPException(404, "循环不存在或无账本记录")
    st = lm.get_status()
    return {
        **st,
        "watch": bool(getattr(lm, "watch", False)),
        "pending": not lm.done,
        "driver": _driver_status(),
    }


@router.post("/loops")
async def create_loop(req: StartLoopReq) -> dict:
    sid = req.session_id or str(uuid.uuid4())
    lm = LoopManager(ui_user_id(), sid)
    lm.start_loop([req.task], [req.condition] if req.condition else [], req.max_iterations)
    lm.watch = bool(req.watch)
    lm.persist()
    _MANAGERS[lm.loop_id] = lm
    _FN_CACHE.pop(lm.loop_id, None)
    if req.run_now:
        asyncio.create_task(_run_one_tick(lm.loop_id))
    return {"loop_id": lm.loop_id, "started": True, "ran_now": bool(req.run_now), "watch": bool(req.watch)}


@router.post("/loops/{loop_id}/add")
async def add_loop(loop_id: str, req: AddLoopReq) -> dict:
    lm = _get_or_restore(loop_id)
    if lm is None:
        raise HTTPException(404, "循环不存在")
    if req.task:
        lm.add_task(req.task)
    if req.condition:
        lm.add_condition(req.condition)

    # 追加后若仍有 pending → 重置终态 + 扩预算 + 重新驱动（镜像 CLI /goal add 死穴修复）。
    has_pending = any(not t.get("done") for t in lm.tasks) or any(
        not c.get("satisfied") for c in lm.conditions
    )
    restarted = False
    if has_pending:
        lm.done = False
        lm.exit_reason = None
        _ensure_budget(lm)
        lm.persist()
        restarted = True
        asyncio.create_task(_run_one_tick(loop_id))
    else:
        lm.persist()
    return {
        "loop_id": loop_id,
        "added_task": bool(req.task),
        "added_condition": bool(req.condition),
        "restarted": restarted,
    }


@router.post("/loops/{loop_id}/stop")
async def stop_loop_endpoint(loop_id: str) -> dict:
    lm = _get_or_restore(loop_id)
    if lm is None:
        raise HTTPException(404, "循环不存在")
    reason = lm.stop_loop()
    lm.persist()
    return {"loop_id": loop_id, "exit_reason": reason, "done": bool(lm.done)}


@router.post("/loops/{loop_id}/tick")
async def tick_loop(loop_id: str) -> dict:
    """手动立即跑一轮（**不受驱动开关限制**；非阻塞，create_task）。"""
    lm = _get_or_restore(loop_id)
    if lm is None:
        raise HTTPException(404, "循环不存在")
    asyncio.create_task(_run_one_tick(loop_id))
    return {"loop_id": loop_id, "started": True}


@router.get("/driver")
async def driver_endpoint() -> dict:
    return _driver_status()
