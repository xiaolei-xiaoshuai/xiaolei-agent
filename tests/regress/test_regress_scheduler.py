"""P1 定时调度器回归守卫（2026-11-25）。

修 bug 必须同 commit 提交回归测试。
覆盖 api.scheduler 的 cron 字段解析 / 触发时刻计算 / 计划增删改 + 持久化 /
派发（monkeypatch run_unified，避免真 LLM）/ CLI 命令面接入 + api 顶层
不 import cli 的 AST 锁。
"""
import ast
import asyncio
import inspect
import json
from datetime import datetime, timedelta, timezone

import pytest

import api.scheduler as sched_mod
from api.scheduler import Scheduler, _parse_cron_field, _next_cron_time


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    """把 XIAOLEI_STATE_DIR 指到 tmp_path，调度器只写隔离目录（hermetic）。"""
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    return tmp_path


def _fresh_sch(tmp_state) -> Scheduler:
    """构造读 XIAOLEI_STATE_DIR 的独立实例（不碰模块级单例）。"""
    return Scheduler()


# ── cron 字段解析 ──
class TestCronField:
    def test_star(self):
        assert _parse_cron_field("*", 0, 5) == set(range(6))

    def test_single(self):
        assert _parse_cron_field("3", 0, 59) == {3}

    def test_step(self):
        assert _parse_cron_field("*/2", 0, 10) == {0, 2, 4, 6, 8, 10}

    def test_range(self):
        assert _parse_cron_field("1-3", 1, 31) == {1, 2, 3}

    def test_comma_list(self):
        assert _parse_cron_field("1,2,5", 1, 31) == {1, 2, 5}

    def test_out_of_range_clamped(self):
        # 超出 [min,max] 的取值被过滤
        assert _parse_cron_field("30-40", 1, 31) == {30, 31}


# ── 触发时刻计算 ──
class TestNextCron:
    def test_daily_time(self):
        now = datetime(2026, 11, 25, 0, 0, 0, tzinfo=timezone.utc)
        nxt = _next_cron_time(now, "30 9 * * *")
        assert nxt is not None
        assert nxt.hour == 9 and nxt.minute == 30

    def test_returns_none_for_bad_field(self):
        # 4 字段 → None
        assert _next_cron_time(datetime(2026, 1, 1, tzinfo=timezone.utc), "* * *") is None

    def test_dow_sunday(self):
        # "0 0 * * 0" = 周日 00:00；匹配时刻必须是 Python weekday()==6 (Sun)
        now = datetime(2026, 11, 25, 0, 0, 0, tzinfo=timezone.utc)
        nxt = _next_cron_time(now, "0 0 * * 0")
        assert nxt is not None
        assert nxt.weekday() == 6

    def test_no_match_within_366_days(self):
        # 二月三十号不存在 → 366 天内找不到
        now = datetime(2026, 11, 25, tzinfo=timezone.utc)
        assert _next_cron_time(now, "0 0 30 2 *") is None


# ── 计划增删改 + 持久化 ──
class TestSchedulerCRUD:
    def test_add_and_list(self, tmp_state):
        sch = _fresh_sch(tmp_state)
        sid = sch.add_schedule("interval", "3600", "每小时检查")
        assert len(sch.list_schedules()) == 1
        got = sch.get_schedule(sid)
        assert got is not None and got["trigger"] == "interval"
        assert got["next_run"] is not None

    def test_remove(self, tmp_state):
        sch = _fresh_sch(tmp_state)
        sid = sch.add_schedule("interval", "60", "任务")
        assert sch.remove_schedule(sid) is True
        assert sch.get_schedule(sid) is None
        assert sch.remove_schedule("no-such-id") is False

    def test_persist_roundtrip(self, tmp_state):
        sch = _fresh_sch(tmp_state)
        sid = sch.add_schedule("cron", "0 9 * * *", "每天早上九点")
        sch2 = _fresh_sch(tmp_state)  # 新实例读回
        assert sch2.get_schedule(sid) is not None
        assert sch2.get_schedule(sid)["trigger"] == "cron"

    def test_invalid_trigger(self, tmp_state):
        sch = _fresh_sch(tmp_state)
        with pytest.raises(ValueError):
            sch.add_schedule("bogus", "1", "任务")

    def test_date_trigger_future_not_done(self, tmp_state):
        sch = _fresh_sch(tmp_state)
        sid = sch.add_schedule("date", "2099-01-01T00:00:00", "一次性")
        got = sch.get_schedule(sid)
        assert got["done"] is False
        assert got["next_run"] is not None

    def test_enable_disable(self, tmp_state):
        sch = _fresh_sch(tmp_state)
        sid = sch.add_schedule("interval", "3600", "任务", enabled=True)
        assert sch.enable_schedule(sid, False) is True
        assert sch.get_schedule(sid)["enabled"] is False
        assert sch.enable_schedule("no-such-id") is False


# ── 派发（monkeypatch run_unified 避免真 LLM）──
class TestDispatch:
    def test_date_dispatch_advances_and_persists(self, tmp_state, monkeypatch):
        """date 一次性：派发到点后 done=True，run_unified 被调一次。"""
        calls = []

        async def fake_run_unified(task, **kw):
            calls.append(task)
            return {"success": True}

        monkeypatch.setattr(sched_mod, "run_unified", fake_run_unified)
        sch = _fresh_sch(tmp_state)
        sid = sch.add_schedule("date", (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
                               "一次性任务")
        # 手动把 next_run 提前到"已到期"
        sch._schedules[sid].next_run = (
            datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()

        async def drive():
            await sch._tick()
            # 等 _dispatch 里 create_task 的 _run_task 跑完（loop 还活着）
            for t in asyncio.all_tasks():
                if t is not asyncio.current_task():
                    await t

        asyncio.run(drive())
        got = sch.get_schedule(sid)
        assert got["run_count"] == 1
        assert got["done"] is True  # date 一次性 → 派发到点即 done
        assert got["next_run"] is None
        assert calls == ["一次性任务"]

    def test_interval_dispatch_keeps_running(self, tmp_state, monkeypatch):
        """interval 触发：单次派发后 run_count+1、next_run 重算、done 保持 False。"""
        calls = []

        async def fake_run_unified(task, **kw):
            calls.append(task)
            return {"success": True}

        monkeypatch.setattr(sched_mod, "run_unified", fake_run_unified)
        sch = _fresh_sch(tmp_state)
        sid = sch.add_schedule("interval", "3600", "每 3600 秒一次", max_runs=1)
        sch._schedules[sid].next_run = (
            datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()

        async def drive():
            await sch._tick()
            for t in asyncio.all_tasks():
                if t is not asyncio.current_task():
                    await t

        asyncio.run(drive())
        got = sch.get_schedule(sid)
        assert got["run_count"] == 1
        assert got["done"] is False  # interval 仍在循环（max_runs 在下一 tick 才判满）
        assert got["next_run"] is not None
        assert calls == ["每 3600 秒一次"]

    def test_no_due_schedules_no_dispatch(self, tmp_state, monkeypatch):
        calls = []

        async def fake_run_unified(task, **kw):
            calls.append(task)
            return {"success": True}

        monkeypatch.setattr(sched_mod, "run_unified", fake_run_unified)
        sch = _fresh_sch(tmp_state)
        sch.add_schedule("interval", "999999", "远期")  # 远未来，未到点
        asyncio.run(sch._tick())
        assert len(calls) == 0



# ── CLI 命令面接入 ──
class TestCliWiring:
    def test_schedule_in_command_map(self):
        from cli.command_parser import CommandType, CommandParser
        assert CommandType.SCHEDULE.value == "schedule"
        parser = CommandParser()
        assert parser.COMMAND_MAP.get("/schedule") is CommandType.SCHEDULE

    def test_schedule_parse_as_nl(self):
        from cli.command_parser import CommandType, CommandParser
        p = CommandParser()
        res = p.parse('/schedule add cron "0 9 * * *" 每天早上九点写日报')
        assert res.command_type is CommandType.SCHEDULE
        # 全文作 action（nl 解析），不被空格截断
        assert res.action.startswith("add cron")
        assert "写日报" in res.action

    def test_schedule_in_handler_map(self):
        # 源码结构守卫：handle_command 的 handler_map 必须含 SCHEDULE 路由
        import cli.enhanced_cli as ec
        src = inspect.getsource(ec)
        assert "CommandType.SCHEDULE" in src
        assert "handle_schedule" in src

    def test_schedule_cli_imports_api_scheduler(self):
        import cli.handlers.schedule_handler as sh
        src = inspect.getsource(sh)
        assert "from api.scheduler import scheduler" in src


# ── api 顶层不 import cli（AST 锁，对齐 ui_command_catalog）──
class TestNoCliImport:
    def _top_cli_imports(self, rel_path):
        import os
        path = os.path.join(os.getcwd(), rel_path)
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        mods = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mods.append(a.name)
            elif isinstance(node, ast.ImportFrom):
                mods.append(node.module or "")
        return [m for m in mods if m == "cli" or m.startswith("cli.")]

    def test_api_scheduler_no_cli(self):
        assert not self._top_cli_imports("api/scheduler.py")

    def test_api_schedule_route_no_cli(self):
        assert not self._top_cli_imports("api/routes/schedule.py")
