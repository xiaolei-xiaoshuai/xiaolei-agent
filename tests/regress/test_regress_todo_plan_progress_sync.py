"""守卫: plan 真实进度 → todo 清单校准 (2026-12-04)。

## 为什么要有这个

真机现场: agent 用 write_todos 写了 8 条 todo（自报 0/8），TaskProgress 靠工具
产出真实推进了前 6 步，但因为 agent 没再调 write_todos，底栏与 Ctrl+T 面板
永久冻结在 0/8。现成 _stale_todos_gate 只在收尾催一次，进行中不管。

## 守卫什么

1. sync_todos_from_plan 用高置信度匹配把 plan step 状态回写 todo
2. 只认精确/包含 (>=0.9)，词汇重叠不回写 —— 防 anti-completion-theater
3. plan_only_mode 跳过（规划模式清单不是执行进度）
4. 无 plan / 无 sid / 无 todo 都 no-op
5. 同时写 ctx.active_todos 与按 sid 注册表
6. TaskProgress.update() 接了校准调用
"""
from types import SimpleNamespace

from core.multi_agent_v2.tools import tool_registry as tr
from core.multi_agent_v2.tools.tool_registry import (
    _ACTIVE_TODOS_BY_SID,
    sync_todos_from_plan,
)

SID = "sync-progress-test"


def _step(i, desc, status):
    return SimpleNamespace(index=i, description=desc, status=status)


def _todos(items):
    return [{"content": c, "status": s} for c, s in items]


def test_sync_calibrates_stale_todos(monkeypatch):
    """8 条自报 pending，plan 真实 6 done/1 running/1 pending → 校准。"""
    descs = [
        "阶段A 开独立分支", "阶段A admin.yaml 加 review", "阶段A activity.yaml 加 like",
        "阶段B router 审核与讨论", "阶段C main_agent 归一化", "阶段E 新增单测",
        "验证 单测全绿", "阶段G 提交 commit",
    ]
    statuses = ["done"] * 6 + ["running", "pending"]
    plan = [_step(i, d, s) for i, (d, s) in enumerate(zip(descs, statuses), 1)]
    ctx = SimpleNamespace(
        session_id=SID, plan=plan, active_todos=_todos([(d, "pending") for d in descs]),
        plan_only_mode=False,
    )
    monkeypatch.setitem(_ACTIVE_TODOS_BY_SID, SID, list(ctx.active_todos))

    changed = sync_todos_from_plan(ctx)
    assert changed is True
    got = [t["status"] for t in _ACTIVE_TODOS_BY_SID[SID]]
    assert got == ["completed"] * 6 + ["in_progress", "pending"]
    # ctx 也同步了
    assert [t["status"] for t in ctx.active_todos] == got


def test_sync_is_idempotent(monkeypatch):
    """已校准后再调一次不再改动。"""
    plan = [_step(1, "写配置", "done")]
    ctx = SimpleNamespace(
        session_id=SID, plan=plan,
        active_todos=_todos([("写配置", "completed")]), plan_only_mode=False,
    )
    monkeypatch.setitem(_ACTIVE_TODOS_BY_SID, SID, list(ctx.active_todos))
    assert sync_todos_from_plan(ctx) is False
    assert _ACTIVE_TODOS_BY_SID[SID][0]["status"] == "completed"


def test_sync_skips_plan_only_mode(monkeypatch):
    """规划模式: 计划清单不是执行进度, 不校准。"""
    plan = [_step(1, "写配置", "done")]
    ctx = SimpleNamespace(
        session_id=SID, plan=plan,
        active_todos=_todos([("写配置", "pending")]), plan_only_mode=True,
    )
    monkeypatch.setitem(_ACTIVE_TODOS_BY_SID, SID, list(ctx.active_todos))
    assert sync_todos_from_plan(ctx) is False
    assert _ACTIVE_TODOS_BY_SID[SID][0]["status"] == "pending"


def test_sync_low_confidence_no_change(monkeypatch):
    """只有词汇重叠(低置信度)不匹配 → status 不动, 防假完成。"""
    plan = [_step(1, "实现用户注册与登录鉴权流程", "done")]
    ctx = SimpleNamespace(
        session_id=SID, plan=plan,
        active_todos=_todos([("验证", "pending")]), plan_only_mode=False,
    )
    monkeypatch.setitem(_ACTIVE_TODOS_BY_SID, SID, list(ctx.active_todos))
    assert sync_todos_from_plan(ctx) is False
    assert _ACTIVE_TODOS_BY_SID[SID][0]["status"] == "pending"


def test_sync_containment_match(monkeypatch):
    """包含匹配 (score 0.9) 也能校准。"""
    plan = [_step(1, "阶段A: admin.yaml 加 activity.review 管理端点", "done")]
    ctx = SimpleNamespace(
        session_id=SID, plan=plan,
        active_todos=_todos([("admin.yaml 加 activity.review", "pending")]),
        plan_only_mode=False,
    )
    monkeypatch.setitem(_ACTIVE_TODOS_BY_SID, SID, list(ctx.active_todos))
    assert sync_todos_from_plan(ctx) is True
    assert _ACTIVE_TODOS_BY_SID[SID][0]["status"] == "completed"


def test_sync_noops(monkeypatch):
    """无 plan / 无 sid / 无 todo → False。"""
    assert sync_todos_from_plan(None) is False
    assert sync_todos_from_plan(SimpleNamespace(session_id=SID, plan=[], active_todos=[("x", "pending")])) is False
    assert sync_todos_from_plan(SimpleNamespace(session_id="", plan=[_step(1, "x", "done")], active_todos=[("x", "pending")])) is False
    assert sync_todos_from_plan(SimpleNamespace(session_id=SID, plan=[_step(1, "x", "done")], active_todos=[])) is False


def test_sync_falls_back_to_registry(monkeypatch):
    """跨轮 ctx.active_todos 空 → 从注册表读并校准。"""
    plan = [_step(1, "写配置", "done")]
    monkeypatch.setitem(_ACTIVE_TODOS_BY_SID, SID, _todos([("写配置", "pending")]))
    ctx = SimpleNamespace(session_id=SID, plan=plan, active_todos=[], plan_only_mode=False)
    assert sync_todos_from_plan(ctx) is True
    assert _ACTIVE_TODOS_BY_SID[SID][0]["status"] == "completed"
    assert [t["status"] for t in ctx.active_todos] == ["completed"]


def test_task_progress_update_wires_sync():
    """TaskProgress.update 里接了校准调用。"""
    from core.multi_agent_v2.agents.task_progress import TaskProgress
    import inspect

    src = inspect.getsource(TaskProgress.update)
    assert "sync_todos_from_plan" in src
