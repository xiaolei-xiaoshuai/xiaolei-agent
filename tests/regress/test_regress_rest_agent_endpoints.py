"""回归守卫: Item 7 REST 层 — /api/agents/* 与 /api/tools/* 端点.

全部委托现有 core.* 实现（spawn_subagent / orchestrate_subagents /
spawn_list_agents / spawn_wait_agent / spawn_interrupt_agent /
ToolRegistry.get_handler），不重复业务逻辑。

守卫范围：
  1. 健康检查 /api/agents/health
  2. POST /api/agents/task 触发子代理（空 description 拒绝）
  3. GET /api/agents/task/{id} 查询任务（未知 id 404）
  4. GET /api/agents/tasks 列出全部任务
  5. DELETE /api/agents/task/{id} 取消（终态 409）
  6. GET /api/agents 列子代理（委托 spawn_list_agents）
  7. POST /api/agents/wait 等邮箱更新（委托 spawn_wait_agent）
  8. POST /api/agents/interrupt 软中断（委托 spawn_interrupt_agent）
  9. POST /api/agents/orchestrate DAG 编排（委托 orchestrate_subagents）
  10. POST /api/tools/{name} 直接工具调用（未知工具 404）
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import pytest

from api.routes import rest_agent as ra
from api.routes.rest_agent import (
    router,
    _tasks,
    spawn_task,
    get_task,
    list_tasks,
    cancel_task,
    list_agents_endpoint,
    wait_agent_endpoint,
    interrupt_agent_endpoint,
    orchestrate_endpoint,
    invoke_tool,
    health,
)


# ═════════════════════════════════════════════════════════════════════════
# Fixture: 每个测试前后清空任务注册表，保证隔离
# ═════════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clear_tasks():
    _tasks.clear()
    yield
    _tasks.clear()


# ═════════════════════════════════════════════════════════════════════════
# 路由注册：所有 10 个端点必须存在
# ═════════════════════════════════════════════════════════════════════════


def test_router_has_all_routes():
    paths = {r.path for r in router.routes}
    expected = {
        "/api/agents/task",
        "/api/agents/task/{task_id}",
        "/api/agents/tasks",
        "/api/agents",
        "/api/agents/wait",
        "/api/agents/interrupt",
        "/api/agents/orchestrate",
        "/api/tools/{tool_name}",
        "/api/agents/health",
    }
    assert expected.issubset(paths), f"缺路由: {expected - paths}"


# ═════════════════════════════════════════════════════════════════════════
# 健康检查
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_health_returns_ok():
    result = await health()
    assert result["status"] == "ok"
    assert result["service"] == "rest_agent"


# ═════════════════════════════════════════════════════════════════════════
# POST /api/agents/task
# ═════════════════════════════════════════════════════════════════════════


class _FakeReq:
    def __init__(self, **kw):
        self.__dict__.update(kw)


async def _run_and_wait(coro):
    """跑协程并给内部 asyncio.create_task 一个调度机会，让背景任务完成。"""
    result = await coro
    await asyncio.sleep(0)
    return result


@pytest.mark.asyncio
async def test_spawn_task_valid(monkeypatch):
    """正常触发：返回 task_id，背景任务完成后状态为 completed。"""

    async def mock_spawn_subagent(**kwargs):
        return {
            "success": True,
            "output": "任务完成",
            "session_id": "sess_abc123",
            "error": "",
        }

    monkeypatch.setattr(ra, "spawn_subagent", mock_spawn_subagent)

    req = _FakeReq(
        description="写一个 hello world",
        subagent_type="general",
        prompt=None,
        auto_decompose=False,
        model=None,
        timeout=None,
        parent_id="",
        user_id="",
        ledger_session="",
    )
    result = await _run_and_wait(spawn_task(req))

    assert "task_id" in result
    assert result["status"] == "running"

    # 背景任务已完成，查状态
    tid = result["task_id"]
    entry = _tasks[tid]
    assert entry["status"] == "completed"
    assert entry["result"]["success"] is True


@pytest.mark.asyncio
async def test_spawn_task_empty_description_rejected():
    """description 为空 → 400。"""
    req = _FakeReq(
        description="",
        subagent_type="general",
        prompt=None,
        auto_decompose=False,
        model=None,
        timeout=None,
        parent_id="",
        user_id="",
        ledger_session="",
    )
    with pytest.raises(Exception) as excinfo:
        await spawn_task(req)
    # FastAPI HTTPException 在直接调用时抛出
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_spawn_task_prompt_falls_back_to_description(monkeypatch):
    """prompt 为 None 时，任务描述应使用 description。"""

    captured = {}

    async def mock_spawn_subagent(**kwargs):
        captured["task_description"] = kwargs.get("task_description")
        return {"success": True, "output": "ok", "session_id": "s1", "error": ""}

    monkeypatch.setattr(ra, "spawn_subagent", mock_spawn_subagent)

    req = _FakeReq(
        description="直接描述",
        subagent_type="general",
        prompt=None,
        auto_decompose=False,
        model=None,
        timeout=None,
        parent_id="",
        user_id="",
        ledger_session="",
    )
    await _run_and_wait(spawn_task(req))
    assert captured["task_description"] == "直接描述"


@pytest.mark.asyncio
async def test_spawn_task_uses_prompt_when_given(monkeypatch):
    """prompt 给定时，任务描述应使用 prompt。"""

    captured = {}

    async def mock_spawn_subagent(**kwargs):
        captured["task_description"] = kwargs.get("task_description")
        return {"success": True, "output": "ok", "session_id": "s1", "error": ""}

    monkeypatch.setattr(ra, "spawn_subagent", mock_spawn_subagent)

    req = _FakeReq(
        description="简短描述",
        subagent_type="build",
        prompt="详细提示词内容",
        auto_decompose=False,
        model=None,
        timeout=None,
        parent_id="",
        user_id="",
        ledger_session="",
    )
    await _run_and_wait(spawn_task(req))
    assert captured["task_description"] == "详细提示词内容"


@pytest.mark.asyncio
async def test_spawn_task_subagent_type_mapping(monkeypatch):
    """subagent_type 字符串应映射为 AgentProfile。"""

    captured = {}

    async def mock_spawn_subagent(**kwargs):
        captured["profile"] = kwargs.get("profile")
        return {"success": True, "output": "ok", "session_id": "s1", "error": ""}

    monkeypatch.setattr(ra, "spawn_subagent", mock_spawn_subagent)

    from core.multi_agent_v2.agents.subagent.types import AgentProfile

    req = _FakeReq(
        description="test",
        subagent_type="explore",
        prompt=None,
        auto_decompose=False,
        model=None,
        timeout=None,
        parent_id="",
        user_id="",
        ledger_session="",
    )
    await _run_and_wait(spawn_task(req))
    assert captured["profile"] is AgentProfile.EXPLORE


@pytest.mark.asyncio
async def test_spawn_task_invalid_type_degrades_to_general(monkeypatch):
    """无效 subagent_type 应降级为 GENERAL，不抛异常。"""

    captured = {}

    async def mock_spawn_subagent(**kwargs):
        captured["profile"] = kwargs.get("profile")
        return {"success": True, "output": "ok", "session_id": "s1", "error": ""}

    monkeypatch.setattr(ra, "spawn_subagent", mock_spawn_subagent)

    from core.multi_agent_v2.agents.subagent.types import AgentProfile

    req = _FakeReq(
        description="test",
        subagent_type="not_a_real_profile",
        prompt=None,
        auto_decompose=False,
        model=None,
        timeout=None,
        parent_id="",
        user_id="",
        ledger_session="",
    )
    await _run_and_wait(spawn_task(req))
    assert captured["profile"] is AgentProfile.GENERAL


# ═════════════════════════════════════════════════════════════════════════
# GET /api/agents/task/{id}
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_get_task_unknown_404():
    with pytest.raises(Exception) as excinfo:
        await get_task("unknown_id_12345")
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_get_task_running():
    _tasks["t1"] = {
        "status": "running",
        "result": None,
        "created_at": 1000.0,
        "finished_at": None,
    }
    result = await get_task("t1")
    assert result["task_id"] == "t1"
    assert result["status"] == "running"
    assert result["result"] is None


@pytest.mark.asyncio
async def test_get_task_completed_with_result():
    _tasks["t2"] = {
        "status": "completed",
        "result": {"success": True, "output": "done"},
        "created_at": 1000.0,
        "finished_at": 2000.0,
    }
    result = await get_task("t2")
    assert result["status"] == "completed"
    assert result["result"]["success"] is True


# ═════════════════════════════════════════════════════════════════════════
# GET /api/agents/tasks
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_list_tasks_empty():
    result = await list_tasks()
    assert result["tasks"] == []


@pytest.mark.asyncio
async def test_list_tasks_sorted_newest_first():
    _tasks["old"] = {
        "status": "completed", "result": None,
        "created_at": 100.0, "finished_at": 200.0,
    }
    _tasks["new"] = {
        "status": "running", "result": None,
        "created_at": 999.0, "finished_at": None,
    }
    result = await list_tasks()
    task_ids = [t["task_id"] for t in result["tasks"]]
    assert task_ids == ["new", "old"], "应按创建时间倒序"


# ═════════════════════════════════════════════════════════════════════════
# DELETE /api/agents/task/{id}
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_cancel_task_unknown_404():
    with pytest.raises(Exception) as excinfo:
        await cancel_task("no_such_task")
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_cancel_task_terminal_409():
    _tasks["t3"] = {
        "status": "completed", "result": None,
        "created_at": 100.0, "finished_at": 200.0,
    }
    with pytest.raises(Exception) as excinfo:
        await cancel_task("t3")
    assert excinfo.value.status_code == 409


@pytest.mark.asyncio
async def test_cancel_task_running_marks_cancelling():
    _tasks["t4"] = {
        "status": "running", "result": None,
        "created_at": 100.0, "finished_at": None,
    }
    result = await cancel_task("t4")
    assert result["status"] == "cancelling"
    assert _tasks["t4"]["status"] == "cancelling"


# ═════════════════════════════════════════════════════════════════════════
# GET /api/agents （委托 spawn_list_agents）
# ═════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_list_agents_delegates(monkeypatch):
    async def mock_list_agents(prefix="", include_completed=False):
        return {
            "success": True,
            "agents": [{"session_id": "s1", "profile": "general", "state": "running"}],
            "live": 1,
        }

    monkeypatch.setattr(ra, "spawn_list_agents", mock_list_agents)

    result = await list_agents_endpoint()
    assert result["success"] is True
    assert result["live"] == 1


@pytest.mark.asyncio
async def test_list_agents_failure_500(monkeypatch):
    async def mock_list_agents(prefix="", include_completed=False):
        return {"success": False, "error": "mailbox 锁死"}

    monkeypatch.setattr(ra, "spawn_list_agents", mock_list_agents)

    with pytest.raises(Exception) as excinfo:
        await list_agents_endpoint()
    assert excinfo.value.status_code == 500


# ═════════════════════════════════════════════════════════════════════════
# POST /api/agents/wait （委托 spawn_wait_agent）
# ═════════════════════════════════════════════════════════════════════════


class _FakeWaitReq:
    def __init__(self, timeout_min=60, timeout_max=600):
        self.timeout_min = timeout_min
        self.timeout_max = timeout_max


@pytest.mark.asyncio
async def test_wait_agent_delegates(monkeypatch):
    async def mock_wait_agent(timeout_min=60, timeout_max=600):
        return {
            "success": True,
            "output": "<wait_agent>sess_abcd 有动静</wait_agent>",
        }

    monkeypatch.setattr(ra, "spawn_wait_agent", mock_wait_agent)

    req = _FakeWaitReq(timeout_min=30, timeout_max=120)
    result = await wait_agent_endpoint(req)
    assert result["success"] is True


@pytest.mark.asyncio
async def test_wait_agent_failure_500(monkeypatch):
    async def mock_wait_agent(timeout_min=60, timeout_max=600):
        return {"success": False, "error": "无后台子代理"}

    monkeypatch.setattr(ra, "spawn_wait_agent", mock_wait_agent)

    with pytest.raises(Exception) as excinfo:
        await wait_agent_endpoint(_FakeWaitReq())
    assert excinfo.value.status_code == 500


# ═════════════════════════════════════════════════════════════════════════
# POST /api/agents/interrupt （委托 spawn_interrupt_agent）
# ═════════════════════════════════════════════════════════════════════════


class _FakeInterruptReq:
    def __init__(self, session_id="s1", reason="测试中断"):
        self.session_id = session_id
        self.reason = reason


@pytest.mark.asyncio
async def test_interrupt_agent_delegates(monkeypatch):
    async def mock_interrupt_agent(session_id, reason=""):
        return {
            "success": True,
            "output": "已打断",
            "previous_state": "running",
            "delivery": "interrupt",
        }

    monkeypatch.setattr(ra, "spawn_interrupt_agent", mock_interrupt_agent)

    req = _FakeInterruptReq(session_id="sess_xyz", reason="用户请求")
    result = await interrupt_agent_endpoint(req)
    assert result["success"] is True


@pytest.mark.asyncio
async def test_interrupt_agent_failure_500(monkeypatch):
    async def mock_interrupt_agent(session_id, reason=""):
        return {"success": False, "error": "未知 session"}

    monkeypatch.setattr(ra, "spawn_interrupt_agent", mock_interrupt_agent)

    with pytest.raises(Exception) as excinfo:
        await interrupt_agent_endpoint(_FakeInterruptReq())
    assert excinfo.value.status_code == 500


# ═════════════════════════════════════════════════════════════════════════
# POST /api/agents/orchestrate （委托 orchestrate_subagents）
# ═════════════════════════════════════════════════════════════════════════


class _FakeOrchReq:
    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.mark.asyncio
async def test_orchestrate_delegates(monkeypatch):
    async def mock_orchestrate_subagents(**kwargs):
        return {
            "success": True,
            "results": [
                {"task_id": "t1", "success": True, "output": "done"},
            ],
            "summary": "全部完成",
        }

    monkeypatch.setattr(ra, "orchestrate_subagents", mock_orchestrate_subagents)

    req = _FakeOrchReq(
        tasks=[{"id": "t1", "description": "任务1", "prompt": "做点什么"}],
        max_concurrent=2,
        task_timeout=None,
        parent_id="",
        model="",
        user_id="",
        ledger_session="",
        cancel_key="",
    )
    result = await orchestrate_endpoint(req)
    assert result["ok"] is True
    assert len(result["results"]) == 1


@pytest.mark.asyncio
async def test_orchestrate_empty_tasks_400():
    req = _FakeOrchReq(
        tasks=[],
        max_concurrent=2,
        task_timeout=None,
        parent_id="",
        model="",
        user_id="",
        ledger_session="",
        cancel_key="",
    )
    with pytest.raises(Exception) as excinfo:
        await orchestrate_endpoint(req)
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_orchestrate_failure_returns_error(monkeypatch):
    async def mock_orchestrate_subagents(**kwargs):
        return {"success": False, "error": "DAG 有环", "results": []}

    monkeypatch.setattr(ra, "orchestrate_subagents", mock_orchestrate_subagents)

    req = _FakeOrchReq(
        tasks=[{"id": "t1", "description": "t1", "prompt": "p"}],
        max_concurrent=2,
        task_timeout=None,
        parent_id="",
        model="",
        user_id="",
        ledger_session="",
        cancel_key="",
    )
    result = await orchestrate_endpoint(req)
    assert result["ok"] is False
    assert "DAG 有环" in result["error"]


# ═════════════════════════════════════════════════════════════════════════
# POST /api/tools/{name} （委托 ToolRegistry.get_handler）
# ═════════════════════════════════════════════════════════════════════════


class _FakeToolReq:
    def __init__(self, args=None):
        self.args = args or {}


@pytest.mark.asyncio
async def test_invoke_tool_unknown_404(monkeypatch):
    class _FakeRegistry:
        def get_handler(self, name):
            return None

    monkeypatch.setattr(ra, "ToolRegistry", lambda: _FakeRegistry())

    with pytest.raises(Exception) as excinfo:
        await invoke_tool("nonexistent_tool_xyz", _FakeToolReq())
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_invoke_tool_success(monkeypatch):
    async def mock_handler(args):
        return {"ok": True, "data": "读取内容", "title": "read_file"}

    class _FakeRegistry:
        def get_handler(self, name):
            if name == "read_file":
                return mock_handler
            return None

    monkeypatch.setattr(ra, "ToolRegistry", lambda: _FakeRegistry())

    result = await invoke_tool("read_file", _FakeToolReq({"path": "/tmp/x.txt"}))
    assert result["ok"] is True
    assert result["data"] == "读取内容"


@pytest.mark.asyncio
async def test_invoke_tool_sync_handler(monkeypatch):
    """同步 handler 也应能被调用（非 coroutine）。"""

    def mock_sync_handler(args):
        return {"ok": True, "data": "sync result"}

    class _FakeRegistry:
        def get_handler(self, name):
            return mock_sync_handler

    monkeypatch.setattr(ra, "ToolRegistry", lambda: _FakeRegistry())

    result = await invoke_tool("some_tool", _FakeToolReq())
    assert result["ok"] is True
    assert result["data"] == "sync result"


@pytest.mark.asyncio
async def test_invoke_tool_exception_500(monkeypatch):
    async def mock_handler_raises(args):
        raise RuntimeError("工具内部崩溃")

    class _FakeRegistry:
        def get_handler(self, name):
            return mock_handler_raises

    monkeypatch.setattr(ra, "ToolRegistry", lambda: _FakeRegistry())

    with pytest.raises(Exception) as excinfo:
        await invoke_tool("failing_tool", _FakeToolReq())
    assert excinfo.value.status_code == 500


# ═════════════════════════════════════════════════════════════════════════
# 边界：任务注册表 GC（上限淘汰）
# ═════════════════════════════════════════════════════════════════════════


def test_gc_tasks_keeps_under_limit():
    """向注册表塞超限任务，GC 后应不超过 _MAX_TASKS。"""
    from api.routes.rest_agent import _MAX_TASKS, _gc_tasks_locked

    for i in range(_MAX_TASKS + 50):
        _tasks[f"tid_{i}"] = {
            "status": "completed",
            "result": None,
            "created_at": float(i),
            "finished_at": float(i),
        }

    assert len(_tasks) > _MAX_TASKS
    _gc_tasks_locked()
    assert len(_tasks) <= _MAX_TASKS
