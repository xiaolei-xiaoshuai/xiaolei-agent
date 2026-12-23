"""回归守卫: 中断(Ctrl-C / 取消)必须把状态落盘, 否则 `-c list` 看不到。

## 现场 (2026-10-27 12:49 真机)

用户跑「搜索百度热搜, 并在桌面生成分析报告」，中途 Ctrl-C。再看:

    python cli.py -c list  →  "没有未完成的任务"

实际落盘: SQLite 里会话状态卡在 `running`、有 2 条消息；`goals/` 空；
`sessions/<sid>.json` 不存在。

## 根因

`run_react` 的三个收尾动作（写会话 JSON / 改会话状态 / 贴未完成便利贴）
全部在**主循环之后**，外层没有 `finally`。Ctrl-C → asyncio 取消 →
`CancelledError`（BaseException，`except Exception` 拦不住）直接穿出函数，
三件事一件都执行不到。

## 修法 (本测试守的东西)

`run_react_guarded` 薄壳: 用 `except BaseException`
兜底调用 `_persist_run_state()`（纯同步 IO），然后原样抛出。覆盖:

- `CancelledError` (Ctrl-C / 硬超时取消)
- `KeyboardInterrupt` (直接打断)
- 其它未捕获异常 → exit_reason=`crashed`

同时保证: 幂等（不重复写）、子代理不建目录、正常完成写 `done` 标记。
"""

import asyncio
import json

import pytest

from core.memory import conversation_ledger as _cl_mod
from core.memory import run_state
from core.memory import task_continuation as tc
from core.memory.session_db_standard import StandardSessionDB
from core.multi_agent_v2.agents import react_core as rc
from core.multi_agent_v2.agents.middleware import RunContext


@pytest.fixture(autouse=True)
def _hermetic_ledger(tmp_path, monkeypatch):
    """C10 翻转后 list_unfinished ① 源读账本（HISTORY_ROOT）+ runs/（XIAOLEI_STATE_DIR）。

    旧测试只设 XIAOLEI_STATE_DIR，账本侧没 monkeypatch → 生产 ~/.xiaolei/history
    被 ① 源捞进清单 → 断言失败。
    """
    monkeypatch.setattr(_cl_mod, "HISTORY_ROOT", tmp_path / "history")

SID = "intr0001"
TASK = "搜索百度热搜, 并在桌面生成分析报告"


def _make_ctx(task: str = TASK, sid: str = SID, subagent: bool = False) -> RunContext:
    ctx = RunContext(task)
    ctx._session_id = sid
    ctx.max_iterations = 10
    ctx._is_subagent = subagent
    return ctx


def _register_running(task: str = TASK, sid: str = SID) -> None:
    """模拟 run_react 开头那次 `upsert(status=running)` + 用户消息落库。"""
    db = StandardSessionDB()
    db.upsert(sid, status="running", meta={"task": task})
    db.record_message(sid, "user", task)
    db.record_message(sid, "tool", "web_search: 东鹏饮料终止与姆巴佩合作…",
                      tool_data={"name": "web_search", "arguments": {"query": "百度热搜"}})


def _patch_impl(monkeypatch, exc: BaseException):
    calls = {"n": 0}

    async def _fake_impl(task_description, *args, **kwargs):
        calls["n"] += 1
        ctx = _make_ctx(task_description)
        # impl 里的真实动作: 挂 ContextVar(供薄壳兜底) + 落原任务锚
        ctx._run_ctx_token = rc._ACTIVE_RUN_CTX.set(ctx)
        run_state.init_run(task_description, SID)
        ctx.react_depth = 2
        ctx.tool_results = [{
            "tool_call": {"name": "web_search", "arguments": {"query": "百度热搜榜"}},
            "success": True,
            "result": {"ok": True},
        }]
        raise exc

    monkeypatch.setattr(rc, "run_react", _fake_impl)
    return calls


class TestInterruptPersists:
    def test_cancelled_error_persists_state(self, monkeypatch):
        _register_running()
        _patch_impl(monkeypatch, asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(rc.run_react_guarded(TASK))

        row = StandardSessionDB().get_session_row(SID)
        assert row is not None, "会话行必须还在"
        assert row["status"] == "interrupted", "中断后状态不能卡在 running"
        meta = json.loads(row["meta_json"] or "{}")
        assert meta.get("exit_reason") == "user_aborted", "原因要能诊断"
        assert meta.get("rounds_done") == 2
        assert meta.get("task") == TASK, "meta 不能被收尾整体覆盖冲掉"

        d = run_state.run_dir(SID)
        assert (d / "task.md").exists(), "原任务锚必须落盘"
        assert (d / "notes.md").exists(), "进度快照必须落盘"

        # 关键: `-c list` 的读侧必须能看见（不依赖 goals/ 便利贴）
        goals = tc._all_unfinished()
        assert [g["session_id"] for g in goals] == [SID]
        assert "手动中断" in tc.render_unfinished_list()

    def test_keyboard_interrupt_persists_state(self, monkeypatch):
        _register_running()
        _patch_impl(monkeypatch, KeyboardInterrupt())

        with pytest.raises(KeyboardInterrupt):
            asyncio.run(rc.run_react_guarded(TASK))

        row = StandardSessionDB().get_session_row(SID)
        assert row["status"] == "interrupted"
        assert json.loads(row["meta_json"])["exit_reason"] == "user_aborted"

    def test_unexpected_exception_marks_crashed(self, monkeypatch):
        _register_running()
        _patch_impl(monkeypatch, RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            asyncio.run(rc.run_react_guarded(TASK))

        row = StandardSessionDB().get_session_row(SID)
        assert row["status"] == "interrupted"
        assert json.loads(row["meta_json"])["exit_reason"] == "crashed"


class TestPersistDiscipline:
    def test_idempotent(self):
        _register_running()
        ctx = _make_ctx()
        rc._persist_run_state(ctx, TASK, reason="user_aborted")
        notes_first = (run_state.run_dir(SID) / "notes.md").read_text(encoding="utf-8")

        rc._persist_run_state(ctx, TASK, reason="crashed")  # 第二次必须直接返回
        notes_second = (run_state.run_dir(SID) / "notes.md").read_text(encoding="utf-8")
        assert notes_first == notes_second, "重复落盘不能覆盖已定稿的原因"

        meta = json.loads(StandardSessionDB().get_session_row(SID)["meta_json"])
        assert meta["exit_reason"] == "user_aborted"

    def test_subagent_writes_nothing(self):
        _register_running()
        ctx = _make_ctx(subagent=True)
        rc._persist_run_state(ctx, TASK, reason="user_aborted")
        assert not run_state.is_run_dir(SID), "子代理不建 runs/ 目录（防目录爆炸）"

    def test_completed_writes_done_marker(self):
        _register_running()
        ctx = _make_ctx()
        ctx.final_answer = "报告已写到桌面: 分析报告.md"
        ctx.exit_reason = "completed_with_answer"
        rc._persist_run_state(ctx, TASK)

        assert run_state.is_done(SID), "完成后必须留 done 标记"
        assert StandardSessionDB().get_session_row(SID)["status"] == "complete"
        assert tc._all_unfinished() == [], "完成的任务不能出现在未完成清单里"

    def test_unfinished_has_no_done_marker(self):
        _register_running()
        ctx = _make_ctx()
        ctx.exit_reason = "round_limit"
        rc._persist_run_state(ctx, TASK)
        assert not run_state.is_done(SID)
        assert [g["session_id"] for g in tc._all_unfinished()] == [SID]


class TestContextVarDiscipline:
    def test_ctx_var_reset_after_normal_return(self, monkeypatch):
        async def _ok_impl(task_description, *args, **kwargs):
            ctx = _make_ctx(task_description)
            ctx._run_ctx_token = rc._ACTIVE_RUN_CTX.set(ctx)
            return {"success": True}

        monkeypatch.setattr(rc, "run_react", _ok_impl)
        assert asyncio.run(rc.run_react_guarded(TASK))["success"] is True
        assert rc._ACTIVE_RUN_CTX.get() is None, "退出后不能把手里的 ctx 留给下一次 run"
