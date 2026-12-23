"""守卫: todo 进度单一数据面 + §4.5 血缘 (2026-12-05, 交接报告 P1 + §4.5)。

## 现场根因

- 2/6 vs 3/6: write_todos 回执只数 status=="completed", TUI 底栏数 completed|done
  → 同一时刻两套口径打架 (真机 08:34 会话)
- 进程内 _ACTIVE_TODOS_BY_SID 重启即丢, 续轮 ctx.active_todos 不恢复 → 底栏读冻结陈旧值
- 被 middleware_kill_* 杀掉时清单停在旧值 (实际 12 节完成, 清单 2/6)
- §4.5 两条 bug: ① pending todo 把已 done 的 PlanStep 打回 pending (进度倒退);
  ② 新增 PlanStep 无血缘, 进度账分不清基线项/新增项

## 守卫什么

1. 计数口径单一来源: todo_store.count_progress 认 completed|done, 回执与 TUI 同用
2. write_todos 归一化/持久化走 todo_store (源码结构守卫)
3. 进度只前进不倒退: pending todo 不得把 done/running 步骤打回
4. 新增项血缘: origin=discovered + discovered_at_round + evidence; todo 带 origin 标记
5. 完成度双计数: 有 discovered 项时回执附「基线 N 项 · 执行中新增 M 项」
6. 新增频率告警: 单次新增 >3 步骤 → extra_contexts 提示走计划修订
7. 持久化 round-trip + 开工恢复 (react_core._restore_todos_on_run_start)
8. 被杀收尾 (react_core._finalize_todos_on_exit): 校准+落盘, 异常不抛
9. TUI load_todos 注册表 miss → 持久化文件回退并回填
"""
from types import SimpleNamespace

import asyncio

import pytest

from core.multi_agent_v2.agents.middleware import PlanStep
from core.multi_agent_v2.tools import todo_store
from core.multi_agent_v2.tools import tool_registry as tr
from core.multi_agent_v2.tools.tool_registry import _ACTIVE_TODOS_BY_SID, _handle_write_todos

SID = "todo-single-source-test"


def _mk_ctx(plan, todos=None, **kw):
    ctx = SimpleNamespace(
        session_id=SID,
        plan=plan,
        active_todos=todos if todos is not None else [],
        tool_results=[],
        react_depth=3,
        plan_only_mode=False,
    )
    for k, v in kw.items():
        setattr(ctx, k, v)
    return ctx


# ── 1. 计数口径 ──────────────────────────────────────────────────────

def test_count_progress_counts_completed_and_done():
    """口径单一来源: completed 与 done 都算完成 (旧回执口径漏 done 的根)。"""
    assert todo_store.count_progress(
        [{"content": "a", "status": "completed"},
         {"content": "b", "status": "done"},
         {"content": "c", "status": "in_progress"},
         {"content": "d", "status": "pending"}]
    ) == (2, 4)
    assert todo_store.todo_is_done("Done") is True
    assert todo_store.todo_is_done("DONE") is True
    assert todo_store.todo_is_done("in_progress") is False


def test_tui_count_delegates_to_todo_store():
    """TUI 底栏 _count_todos 与回执同口径 — 2/6 vs 3/6 不再可能。"""
    from cli.tui_chrome import ChromeCollector

    fake_self = SimpleNamespace()
    todos = [{"content": "a", "status": "done"}, {"content": "b", "status": "pending"}]
    assert ChromeCollector._count_todos(fake_self, todos) == todo_store.count_progress(todos)
    # 源码结构: 底栏计数不再自带口径, 走单一来源
    import inspect
    src = inspect.getsource(ChromeCollector._count_todos)
    assert "todo_store.count_progress" in src
    assert "completed" not in src  # 旧口径字符串不许回来


def test_write_todos_receipt_uses_single_source():
    """write_todos 回执计数走 todo_store.count_progress (源码结构守卫)。"""
    import inspect
    src = inspect.getsource(_handle_write_todos)
    assert "todo_store.count_progress" in src
    assert 'sum(1 for t in todos if t.get("status") == "completed")' not in src
    # "done" 字形与 "completed" 同款, 计数算完成时清单也画完成
    assert '"done": "☑"' in src


# ── 2/3. 前进不倒退 + 血缘 ──────────────────────────────────────────

def test_pending_todo_cannot_regress_done_step():
    """§4.5 规则1: 新 pending todo 匹配到已 done 步骤 → 步骤保持 done。"""
    step = PlanStep(index=1, description="阶段A 开独立分支", status="done")
    ctx = _mk_ctx(plan=[step], todos=[
        {"content": "阶段A 开独立分支", "status": "pending"},
    ])
    res = asyncio.run(_handle_write_todos({"todos": ctx.active_todos}, ctx))
    assert step.status == "done"
    assert res["ok"] is True


def test_pending_todo_cannot_regress_running_step():
    """§4.5 规则1: 旧代码同时把 done/running 打回 pending — running 也须守卫。

    守卫 pending→running 的回退路径, 防「pending→pending/回退」旧分支从
    docstring/实现任一处复活 (此处 running 步骤不得被新 pending todo 打回)。
    """
    step = PlanStep(index=1, description="阶段B 运行中任务", status="running")
    ctx = _mk_ctx(plan=[step], todos=[
        {"content": "阶段B 运行中任务", "status": "pending"},
    ])
    res = asyncio.run(_handle_write_todos({"todos": ctx.active_todos}, ctx))
    assert step.status == "running"
    assert res["ok"] is True


def test_new_step_carries_lineage():
    """§4.5 规则2: 匹配不上的新 todo → PlanStep origin=discovered + 轮次 + 依据。"""
    ctx = _mk_ctx(plan=[PlanStep(index=1, description="步骤A", status="done")], todos=[
        {"content": "步骤A", "status": "completed"},
        {"content": "补一个回归测试文件", "status": "pending"},
    ])
    ctx.tool_results = [{"success": True, "tool_call": {"name": "execute_shell", "arguments": {}}}]
    asyncio.run(_handle_write_todos({"todos": ctx.active_todos}, ctx))

    new_steps = [s for s in ctx.plan if s.description == "补一个回归测试文件"]
    assert len(new_steps) == 1
    s = new_steps[0]
    assert s.origin == "discovered"
    assert s.discovered_at_round == 3
    assert s.evidence == "execute_shell"
    # 原计划步骤血缘保持 planned
    assert ctx.plan[0].origin == "planned"
    # todo 级血缘: 新项带 origin 标记, 旧项不带
    origins = {t["content"]: t.get("origin") for t in ctx.active_todos}
    assert origins["补一个回归测试文件"] == "discovered"
    assert origins["步骤A"] is None


def test_matched_discovered_step_inherits_origin():
    """todo 匹配到既有 discovered 步骤 → 血缘继承 (双计数口径才准)。"""
    step = PlanStep(index=1, description="补一个回归测试文件", status="pending",
                    origin="discovered")
    ctx = _mk_ctx(plan=[step], todos=[{"content": "补一个回归测试文件", "status": "in_progress"}])
    asyncio.run(_handle_write_todos({"todos": ctx.active_todos}, ctx))
    assert ctx.active_todos[0].get("origin") == "discovered"


# ── 4. 双计数回执 ───────────────────────────────────────────────────

def test_receipt_dual_count_when_discovered():
    """§4.5 规则3: 有新增项时回执附「基线 N 项 · 执行中新增 M 项」。"""
    ctx = _mk_ctx(plan=[PlanStep(index=1, description="步骤A", status="done")], todos=[
        {"content": "步骤A", "status": "completed"},
        {"content": "新增B", "status": "pending"},
        {"content": "新增C", "status": "pending"},
    ])
    res = asyncio.run(_handle_write_todos({"todos": ctx.active_todos}, ctx))
    assert "✅ 任务清单已更新 (1/3 完成)" in res["data"]
    assert "基线 1 项" in res["data"]
    assert "执行中新增 2 项" in res["data"]


def test_receipt_no_dual_count_when_pure_baseline():
    """全基线项: 不出现双计数行 (不制造噪声)。"""
    ctx = _mk_ctx(plan=[PlanStep(index=1, description="步骤A", status="done")], todos=[
        {"content": "步骤A", "status": "completed"},
    ])
    res = asyncio.run(_handle_write_todos({"todos": ctx.active_todos}, ctx))
    assert "执行中新增" not in res["data"]


# ── 5. 新增频率告警 ─────────────────────────────────────────────────

def test_new_step_frequency_alert_above_threshold():
    """§4.5 规则4: 单次新增 >3 步骤 → extra_contexts 控制面告警。"""
    ctx = _mk_ctx(plan=[PlanStep(index=1, description="基线步骤", status="done")], todos=[
        {"content": "基线步骤", "status": "completed"},
    ] + [{"content": f"新增项{i}", "status": "pending"} for i in range(4)])
    res = asyncio.run(_handle_write_todos({"todos": ctx.active_todos}, ctx))
    assert any("计划修订" in x for x in (res.get("_extra_contexts") or []))


def test_no_frequency_alert_at_or_below_threshold():
    """≤3 项不告警。"""
    ctx = _mk_ctx(plan=[PlanStep(index=1, description="基线步骤", status="done")], todos=[
        {"content": "基线步骤", "status": "completed"},
    ] + [{"content": f"新增项{i}", "status": "pending"} for i in range(3)])
    res = asyncio.run(_handle_write_todos({"todos": ctx.active_todos}, ctx))
    assert not any("计划修订" in x for x in (res.get("_extra_contexts") or []))


# ── 6. 持久化 round-trip + 开工恢复 ─────────────────────────────────

def test_persist_and_restore_roundtrip(monkeypatch, tmp_path):
    """persist → load 跨进程语义: 归一化保真 (含 origin 血缘)。"""
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    todos = [
        {"content": "a", "status": "completed"},
        {"content": "b", "status": "in_progress", "origin": "discovered"},
        {"content": "c", "status": "pending"},
    ]
    assert todo_store.persist_todos(SID, todos) is True
    got = todo_store.load_persisted_todos(SID)
    assert [t["status"] for t in got] == ["completed", "in_progress", "pending"]
    assert got[1]["origin"] == "discovered"
    assert "origin" not in got[0]
    # 无 sid 文件 → []
    assert todo_store.load_persisted_todos("nobody-here") == []
    # 坏 sid (路径穿越) 不写不读
    assert todo_store.persist_todos("../evil", todos) is False
    assert todo_store.load_persisted_todos("../evil") == []


def test_restore_on_run_start_backfills_ctx_and_registry(monkeypatch, tmp_path):
    """P1.2: 续轮/重启后 ctx.active_todos 空 → 按 sid 读回, 回填 ctx + 注册表。"""
    from core.multi_agent_v2.agents import react_core

    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    todo_store.persist_todos(SID, [
        {"content": "a", "status": "completed"},
        {"content": "b", "status": "pending"},
    ])
    monkeypatch.delitem(_ACTIVE_TODOS_BY_SID, SID, raising=False)

    ctx = _mk_ctx(plan=[], todos=[])
    react_core._restore_todos_on_run_start(ctx)
    assert [t["status"] for t in ctx.active_todos] == ["completed", "pending"]
    assert _ACTIVE_TODOS_BY_SID[SID][0]["status"] == "completed"

    # ctx 已有清单 → 不动 (实时值优先)
    ctx2 = _mk_ctx(plan=[], todos=[{"content": "fresh", "status": "pending"}])
    react_core._restore_todos_on_run_start(ctx2)
    assert ctx2.active_todos == [{"content": "fresh", "status": "pending"}]
    # 无 sid → no-op
    ctx3 = SimpleNamespace(session_id="", active_todos=[])
    react_core._restore_todos_on_run_start(ctx3)
    assert ctx3.active_todos == []


def test_finalize_on_exit_calibrates_and_persists(monkeypatch, tmp_path):
    """P1.3: 被 middleware_kill_* 杀掉前 — plan 真实进度校准 + 落盘, 永不抛。"""
    from core.multi_agent_v2.agents import react_core

    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    plan = [
        PlanStep(index=1, description="写配置", status="done"),
        PlanStep(index=2, description="跑验证", status="pending"),
    ]
    ctx = _mk_ctx(plan=plan, todos=[
        {"content": "写配置", "status": "pending"},   # 冻结在旧值
        {"content": "跑验证", "status": "pending"},
    ])
    react_core._finalize_todos_on_exit(ctx)
    # 高置信度匹配回写: 写配置 done → completed; 跑验证无进展不动
    assert [t["status"] for t in ctx.active_todos] == ["completed", "pending"]
    # 且已落盘, 下次开工可恢复
    assert todo_store.load_persisted_todos(SID)[0]["status"] == "completed"

    # 异常安全: plan 缺失 / sync 抛错都不炸
    ctx2 = SimpleNamespace(session_id=SID, plan=None, active_todos=[])
    react_core._finalize_todos_on_exit(ctx2)  # 不抛即通过


# ── 7. TUI 持久化回退 ────────────────────────────────────────────────

def test_load_todos_falls_back_to_persisted_file(monkeypatch, tmp_path):
    """P1.2: 注册表 miss (进程重启) → load_todos 读持久化文件并回填注册表。"""
    from cli import tui_chrome

    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    todo_store.persist_todos(SID, [{"content": "persisted-item", "status": "completed"}])
    monkeypatch.delitem(tr._ACTIVE_TODOS_BY_SID, SID, raising=False)

    # ctx 空 (无 _ACTIVE_RUN_CTX) + 注册表 miss → 持久化文件命中
    got = tui_chrome.load_todos(SID)
    assert got and got[0]["content"] == "persisted-item"
    assert got[0]["status"] == "completed"
    # 已回填注册表: 第二次读走内存
    assert tr._ACTIVE_TODOS_BY_SID[SID][0]["status"] == "completed"
    # 无持久化文件的 sid → []
    assert tui_chrome.load_todos("ghost-sid") == []
