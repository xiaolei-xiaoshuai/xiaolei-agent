"""api/scheduler.py — 进程内轻量级任务调度器。

只依赖 stdlib + core.*（严禁 import cli，见 api/routes/*.py AST 锁：
tests/regress/test_regress_ui_command_catalog.py 锁定 api 顶层不得 import cli）。

触发器：
  - date   : 一次性，在给定 ISO 时刻运行；
  - interval : 每 N 秒重复运行；
  - cron   : 标准 5 位 cron 表达式（* /N N-M N,M，dow 0=周日）。

到点后通过 run_unified 派发一条 ReAct 任务；计划持久化到
data_path("schedule")/<id>.json（XIAOLEI_STATE_DIR 可覆盖，测试 hermetic）。
背景轮询默认关（XIAOLEI_SCHEDULER=1 开），避免无人值守后台作业惊扰用户；
无运行中的 event loop 时只落盘计划，不后台派发。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.paths import data_path
from core.multi_agent_v2.agents.unified_agent import run_unified

logger = logging.getLogger(__name__)

_ENABLE_ENV = "XIAOLEI_SCHEDULER"
_TICK_INTERVAL = 1.0  # 背景轮询间隔（秒）


def _schedule_dir() -> Path:
    """计划文件目录（仅解析路径，不自动创建，避免 import 时污染生产目录）。"""
    return data_path("schedule")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


# ---------------------------------------------------------------------------
# cron 字段解析（stdlib-only，不依赖 croniter）
# ---------------------------------------------------------------------------

def _parse_cron_field(expr: str, min_v: int, max_v: int) -> set:
    """把 cron 一位（如 */5, 1-3, 1,2,5, *）解析为合法取值集合。"""
    values: set = set()
    for part in (e.strip() for e in expr.split(",") if e.strip()):
        step = 1
        if "/" in part:
            base, _, step_s = part.partition("/")
            step = int(step_s) if step_s else 1
        else:
            base = part
        if base == "*":
            start, end = min_v, max_v
        elif "-" in base:
            lo, _, hi = base.partition("-")
            start, end = int(lo), int(hi)
        else:
            start = end = int(base)
        for v in range(start, end + 1, step):
            if min_v <= v <= max_v:
                values.add(v)
    return values


def _next_cron_time(now: datetime, cron_expr: str) -> Optional[datetime]:
    """返回 >= now+1min 的下一次 cron 命中时刻；366 天内找不到返回 None。

    cron dow：0=周日；Python weekday()：0=周一..6=周日，故 cron_dow=(wday+1)%7。
    """
    fields = cron_expr.split()
    if len(fields) != 5:
        return None
    mins = _parse_cron_field(fields[0], 0, 59)
    hours = _parse_cron_field(fields[1], 0, 23)
    doms = _parse_cron_field(fields[2], 1, 31)
    months = _parse_cron_field(fields[3], 1, 12)
    dows = _parse_cron_field(fields[4], 0, 6)

    t = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    end = now + timedelta(days=366)
    while t <= end:
        cron_dow = (t.weekday() + 1) % 7
        if (t.minute in mins and t.hour in hours and t.day in doms
                and t.month in months and cron_dow in dows):
            return t
        if t.month not in months:
            t = datetime(t.year + 1, 1, 1, tzinfo=timezone.utc) if t.month == 12 \
                else datetime(t.year, t.month + 1, 1, tzinfo=timezone.utc)
            continue
        if t.hour not in hours:
            t = (t + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
            continue
        t += timedelta(minutes=1)
    return None


@dataclass
class Schedule:
    id: str
    trigger: str  # date | interval | cron
    expr: str     # ISO datetime / 秒数 / cron 表达式
    task: str
    user_id: str = "default_user"
    session_id: str = ""
    enabled: bool = True
    max_runs: Optional[int] = None  # None = 无限
    run_count: int = 0
    created_at: str = field(default_factory=lambda: _iso(_now()))
    next_run: Optional[str] = None
    last_run: Optional[str] = None
    last_result: Optional[str] = None
    done: bool = False


class Scheduler:
    """进程内调度器（模块级单例 scheduler）。"""

    def __init__(self) -> None:
        self._schedules: Dict[str, Schedule] = {}
        self._task: Optional[asyncio.Task] = None
        self._load()

    # ── 持久化 ──
    def _file_path(self, sid: str) -> Path:
        return _schedule_dir() / f"{sid}.json"

    def _load(self) -> None:
        d = _schedule_dir()
        if not d.exists():
            return
        for p in d.glob("*.json"):
            try:
                sched = Schedule(**json.loads(p.read_text(encoding="utf-8")))
                self._schedules[sched.id] = sched
            except Exception as e:  # 损坏的计划文件不应阻塞启动
                logger.warning("跳过损坏的计划文件 %s: %s", p, e)

    def _persist(self, sched: Schedule) -> None:
        d = _schedule_dir()
        d.mkdir(parents=True, exist_ok=True)
        self._file_path(sched.id).write_text(
            json.dumps(asdict(sched), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ── 触发时刻计算 ──
    def _compute_next_run(self, sched: Schedule, from_now: datetime) -> Optional[str]:
        if sched.trigger == "date":
            return _iso(_parse_iso(sched.expr))
        if sched.trigger == "interval":
            try:
                sec = float(sched.expr)
            except ValueError:
                return None
            return _iso(from_now + timedelta(seconds=sec))
        if sched.trigger == "cron":
            nxt = _next_cron_time(from_now, sched.expr)
            return _iso(nxt) if nxt else None
        return None

    # ── 公共 API ──
    def add_schedule(self, trigger: str, expr: str, task: str,
                     user_id: str = "default_user",
                     session_id: Optional[str] = None,
                     max_runs: Optional[int] = None,
                     enabled: bool = True) -> str:
        """新建一条计划并持久化，返回 schedule_id。"""
        if trigger not in ("date", "interval", "cron"):
            raise ValueError(f"未知触发器: {trigger}")
        sid = str(uuid.uuid4())
        now = _now()
        sess = session_id or str(uuid.uuid4())
        sched = Schedule(
            id=sid, trigger=trigger, expr=expr, task=task,
            user_id=user_id, session_id=sess,
            enabled=enabled, max_runs=max_runs, created_at=_iso(now),
        )
        sched.next_run = self._compute_next_run(sched, now)
        if sched.next_run is None:
            sched.done = True
        self._schedules[sid] = sched
        self._persist(sched)
        logger.info("调度计划已添加: id=%s trigger=%s expr=%s next_run=%s",
                    sid[:8], trigger, expr, sched.next_run)
        return sid

    def list_schedules(self) -> List[dict]:
        return [asdict(s) for s in self._schedules.values()]

    def get_schedule(self, sid: str) -> Optional[dict]:
        s = self._schedules.get(sid)
        return asdict(s) if s else None

    def remove_schedule(self, sid: str) -> bool:
        if sid not in self._schedules:
            return False
        self._schedules.pop(sid, None)
        try:
            self._file_path(sid).unlink()
        except FileNotFoundError:
            pass
        return True

    def enable_schedule(self, sid: str, enabled: bool = True) -> bool:
        s = self._schedules.get(sid)
        if s is None:
            return False
        s.enabled = enabled
        if enabled and not s.done:
            s.next_run = self._compute_next_run(s, _now())
        self._persist(s)
        return True

    # ── 背景循环 ──
    def start(self) -> None:
        """启动背景调度循环（需在已运行的 event loop 内调用；幂等）。"""
        if self._task is not None and not self._task.done():
            return  # 已在跑
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("调度器未启动：当前无运行中的 event loop，计划仅落盘不后台派发")
            return
        self._task = asyncio.create_task(self._loop())
        logger.info("调度器背景循环已启动（tick %.0fs）", _TICK_INTERVAL)

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            self._task = None
        logger.info("调度器已停止")

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(_TICK_INTERVAL)
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # 单次 tick 异常不拖死调度器
                logger.warning("调度器 tick 异常: %s", e)

    async def _tick(self) -> None:
        now = _now()
        due: List[Schedule] = []
        for sched in list(self._schedules.values()):
            if not sched.enabled or sched.done:
                continue
            nr = sched.next_run
            if nr is None:
                continue
            if _parse_iso(nr) <= now:
                due.append(sched)
        for sched in due:
            await self._dispatch(sched)

    async def _dispatch(self, sched: Schedule) -> None:
        """派发一条 ReAct 任务（不阻塞 tick 循环）。"""
        if sched.max_runs is not None and sched.run_count >= sched.max_runs:
            sched.done = True
            self._persist(sched)
            return
        # 重算下一次触发时刻（interval/cron 循环；date 一次性后 done）
        if sched.trigger == "date":
            next_run: Optional[str] = None
            sched.done = True
        else:
            next_run = self._compute_next_run(sched, _now())
            if next_run is None:
                sched.done = True
        sched.next_run = next_run
        sched.last_run = _iso(_now())
        sched.run_count += 1
        self._persist(sched)
        # 后台启动 run_unified，不阻塞调度 tick
        asyncio.create_task(self._run_task(sched))

    async def _run_task(self, sched: Schedule) -> None:
        try:
            result = await run_unified(
                sched.task,
                max_rounds=0,
                user_id=sched.user_id,
                session_id=sched.session_id,
                mode="react",
            )
            ok = bool(result.get("success")) if isinstance(result, dict) else bool(result)
            sched.last_result = "ok" if ok else f"failed: {result.get('error', '')}"
        except Exception as e:  # 单次任务失败不杀调度器
            logger.error("计划任务执行失败 (id=%s): %s", sched.id[:8], e)
            sched.last_result = f"error: {e}"
        self._persist(sched)


# 模块级单例（与 api/routes/*.py、cli handler 共享）
scheduler = Scheduler()


def start_if_env() -> None:
    """若 XIAOLEI_SCHEDULER=1 且当前在 event loop 内，启动背景循环。供 lifespan 调用。"""
    if (os.environ.get(_ENABLE_ENV, "") or "").strip().lower() in ("on", "1", "true", "yes"):
        scheduler.start()
