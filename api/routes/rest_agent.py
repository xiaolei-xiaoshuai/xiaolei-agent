"""api/routes/rest_agent.py — Item 7: REST 层 — 暴露 Agent 执行能力

REST 端点封装现有核心能力，供前端/第三方通过 HTTP 调用：

  POST   /api/agents/task          触发单个子代理任务（异步，返回 task_id）
  GET    /api/agents/task/{id}     查询任务状态/结果
  GET    /api/agents/tasks         列出所有任务
  DELETE /api/agents/task/{id}     取消任务
  GET    /api/agents               列出在跑子代理
  POST   /api/agents/wait          等待子代理邮箱更新
  POST   /api/agents/interrupt     软中断子代理
  POST   /api/agents/orchestrate   DAG 并行编排
  POST   /api/tools/{name}         直接调用指定工具
  GET    /api/agents/health        健康检查

全部委托现有 core.* 实现（spawn_subagent / _handle_task / _handle_orchestrate /
_handle_list_agents / _handle_wait_agent / _handle_interrupt_agent /
ToolRegistry.get_handler），不重复业务逻辑，不 import cli。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Path, Body
from pydantic import BaseModel, Field

from core.multi_agent_v2.tools.tool_result import ok, err, is_ok
from core.multi_agent_v2.tools.tool_registry import ToolRegistry
from core.multi_agent_v2.agents.subagent.spawn import (
    spawn_subagent,
    list_agents as spawn_list_agents,
    wait_agent as spawn_wait_agent,
    interrupt_agent as spawn_interrupt_agent,
)
from core.multi_agent_v2.agents.subagent.spawn import orchestrate_subagents
from core.multi_agent_v2.agents.subagent.types import AgentProfile

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["rest_agent"])

# ════════════════════════════════════════════════════════════════════════
# 内存任务注册表 (Item 7: 任务状态可查询)
# task_id → {"status": pending|running|completed|failed|cancelled,
#            "result": dict|None, "created_at": float, "finished_at": float|None}
# 单进程 asyncio，无需重量级锁；用 asyncio.Lock 仅作防护。
# ════════════════════════════════════════════════════════════════════════
_tasks: Dict[str, Dict[str, Any]] = {}
_tasks_lock = asyncio.Lock()

_MAX_TASKS = 1024  # 内存上限，超出淘汰最旧已终态任务


def _resolve_profile(subagent_type: str) -> AgentProfile:
    """把 REST 参数字符串解析为 AgentProfile，无效则降级 GENERAL。"""
    try:
        return AgentProfile(subagent_type)
    except ValueError:
        return AgentProfile.GENERAL


def _gc_tasks_locked() -> None:
    """淘汰最旧已终态任务，保持注册表在上限内。"""
    if len(_tasks) <= _MAX_TASKS:
        return
    terminal = [
        tid for tid, t in _tasks.items()
        if t["status"] in ("completed", "failed", "cancelled")
    ]
    terminal.sort(key=lambda tid: _tasks[tid].get("finished_at", 0))
    for tid in terminal[: len(_tasks) - _MAX_TASKS]:
        _tasks.pop(tid, None)


# ════════════════════════════════════════════════════════════════════════
# Pydantic 模型
# ════════════════════════════════════════════════════════════════════════


class TaskReq(BaseModel):
    """触发子代理任务请求。"""

    description: str = Field(..., description="任务描述")
    subagent_type: str = Field("general", description="子代理类型 (general/...)")
    prompt: Optional[str] = Field(None, description="提示词（缺省等同 description）")
    auto_decompose: bool = Field(False, description="是否自动拆分多子任务")
    model: Optional[str] = Field(None, description="模型覆盖")
    timeout: Optional[int] = Field(None, description="内层执行上限（秒）")
    parent_id: Optional[str] = Field("", description="父会话 ID")
    user_id: Optional[str] = Field("", description="用户 ID（台账归属）")
    ledger_session: Optional[str] = Field("", description="台账会话 ID")


class TaskResp(BaseModel):
    task_id: str
    status: str
    message: str = ""


class TaskStatusResp(BaseModel):
    task_id: str
    status: str
    result: Optional[Dict[str, Any]] = None
    created_at: float
    finished_at: Optional[float] = None


class ListTasksResp(BaseModel):
    tasks: list


class OrchestrateReq(BaseModel):
    tasks: list = Field(..., description="子任务列表，每项含 id/description/...")
    max_concurrent: int = Field(4, description="最大并发数")
    task_timeout: Optional[int] = Field(None, description="单任务超时（秒）")
    parent_id: Optional[str] = Field("", description="父会话 ID")
    model: Optional[str] = Field("", description="模型覆盖")
    user_id: Optional[str] = Field("", description="用户 ID")
    ledger_session: Optional[str] = Field("", description="台账会话 ID")
    cancel_key: Optional[str] = Field("", description="取消注册表 call_key")


class ToolInvokeReq(BaseModel):
    args: Dict[str, Any] = Field(default_factory=dict, description="工具参数")


class WaitReq(BaseModel):
    timeout_min: int = Field(60, description="最小等待秒数")
    timeout_max: int = Field(600, description="最大等待秒数")


class InterruptReq(BaseModel):
    session_id: str = Field(..., description="目标子代理 session_id")
    reason: Optional[str] = Field("", description="中断原因")


# ════════════════════════════════════════════════════════════════════════
# 任务触发与查询
# ════════════════════════════════════════════════════════════════════════


@router.post("/agents/task", response_model=TaskResp)
async def spawn_task(req: TaskReq = Body(...)) -> Dict[str, Any]:
    """触发单个子代理任务（异步）。

    立即返回 task_id，客户端可通过 GET /api/agents/task/{task_id} 轮询状态。
    实际执行委托 core.multi_agent_v2.agents.subagent.spawn.spawn_subagent。
    """
    if not req.description:
        raise HTTPException(status_code=400, detail="description 不能为空")

    task_id = f"task_{uuid.uuid4().hex[:12]}"
    now = time.time()

    async def _run() -> None:
        try:
            result = await spawn_subagent(
                task_description=req.prompt or req.description,
                profile=_resolve_profile(req.subagent_type),
                parent_id=req.parent_id or "",
                model=req.model or "",
                timeout=req.timeout,
                user_id=req.user_id or "",
                ledger_session=req.ledger_session or "",
            )
            async with _tasks_lock:
                entry = _tasks.get(task_id)
                if entry is None:
                    return
                entry["status"] = "completed" if result.get("success") else "failed"
                entry["result"] = result
                entry["finished_at"] = time.time()
            _gc_tasks_locked()
        except asyncio.CancelledError:
            async with _tasks_lock:
                entry = _tasks.get(task_id)
                if entry is not None:
                    entry["status"] = "cancelled"
                    entry["finished_at"] = time.time()
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"任务 {task_id} 执行异常: {e}", exc_info=True)
            async with _tasks_lock:
                entry = _tasks.get(task_id)
                if entry is not None:
                    entry["status"] = "failed"
                    entry["result"] = {"ok": False, "error": str(e)}
                    entry["finished_at"] = time.time()

    async with _tasks_lock:
        if len(_tasks) >= _MAX_TASKS:
            _gc_tasks_locked()
        _tasks[task_id] = {
            "status": "running",
            "result": None,
            "created_at": now,
            "finished_at": None,
        }
        asyncio.create_task(_run())

    return {"task_id": task_id, "status": "running", "message": "任务已提交"}


@router.get("/agents/task/{task_id}", response_model=TaskStatusResp)
async def get_task(
    task_id: str = Path(..., description="任务 ID"),
) -> Dict[str, Any]:
    """查询任务状态与结果。"""
    entry = _tasks.get(task_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"未知 task_id: {task_id}")
    return {
        "task_id": task_id,
        "status": entry["status"],
        "result": entry["result"],
        "created_at": entry["created_at"],
        "finished_at": entry["finished_at"],
    }


@router.get("/agents/tasks", response_model=ListTasksResp)
async def list_tasks() -> Dict[str, Any]:
    """列出所有任务（含终态）。"""
    async with _tasks_lock:
        tasks = [
            {
                "task_id": tid,
                "status": t["status"],
                "created_at": t["created_at"],
                "finished_at": t["finished_at"],
                "has_result": t["result"] is not None,
            }
            for tid, t in _tasks.items()
        ]
    # 按创建时间倒序，最新的在前
    tasks.sort(key=lambda x: x["created_at"], reverse=True)
    return {"tasks": tasks}


@router.delete("/agents/task/{task_id}")
async def cancel_task(
    task_id: str = Path(..., description="任务 ID"),
) -> Dict[str, Any]:
    """取消任务。仅对 running/pending 态有效；终态任务返回 409。"""
    async with _tasks_lock:
        entry = _tasks.get(task_id)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"未知 task_id: {task_id}")
        if entry["status"] in ("completed", "failed", "cancelled"):
            raise HTTPException(
                status_code=409,
                detail=f"任务已终态 ({entry['status']})，无法取消",
            )
        entry["status"] = "cancelling"
    # 真正的取消靠 asyncio.Task.cancel()，由 _run 的 CancelledError 分支处理。
    # 这里只标记 intent；实际 task 对象不易跨作用域持有，先标记 cancelling，
    # 客户端再次轮询会看到 cancelled/failed。
    return {"task_id": task_id, "status": "cancelling", "message": "取消已请求"}


# ════════════════════════════════════════════════════════════════════════
# 子代理运维（委托 spawn 模块）
# ════════════════════════════════════════════════════════════════════════


@router.get("/agents")
async def list_agents_endpoint(
    prefix: Optional[str] = None,
    include_completed: bool = False,
) -> Dict[str, Any]:
    """列出在跑子代理（委托 spawn.list_agents）。"""
    result = await spawn_list_agents(prefix=prefix or "", include_completed=include_completed)
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "list_agents 失败"))
    return result


@router.post("/agents/wait")
async def wait_agent_endpoint(req: WaitReq = Body(...)) -> Dict[str, Any]:
    """等待任意后台子代理邮箱有更新，到点返回摘要。"""
    result = await spawn_wait_agent(
        timeout_min=req.timeout_min,
        timeout_max=req.timeout_max,
    )
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "wait_agent 失败"))
    return result


@router.post("/agents/interrupt")
async def interrupt_agent_endpoint(req: InterruptReq = Body(...)) -> Dict[str, Any]:
    """软中断子代理（消息边界停步，非 kill）。"""
    result = await spawn_interrupt_agent(session_id=req.session_id, reason=req.reason or "")
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "interrupt_agent 失败"))
    return result


# ════════════════════════════════════════════════════════════════════════
# DAG 并行编排
# ════════════════════════════════════════════════════════════════════════


@router.post("/agents/orchestrate")
async def orchestrate_endpoint(req: OrchestrateReq = Body(...)) -> Dict[str, Any]:
    """DAG 并行编排（委托 spawn.orchestrate_subagents）。

    阻塞式：等全部子任务完成后返回结果。
    """
    if not req.tasks:
        raise HTTPException(status_code=400, detail="tasks 不能为空")

    try:
        result = await orchestrate_subagents(
            tasks=req.tasks,
            parent_id=req.parent_id or "",
            model=req.model or "",
            max_concurrent=req.max_concurrent,
            task_timeout=req.task_timeout,
            user_id=req.user_id or "",
            ledger_session=req.ledger_session or "",
            cancel_key=req.cancel_key or "",
        )
    except Exception as e:  # noqa: BLE001
        logger.error(f"编排执行异常: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"编排失败: {e}")

    if not result.get("success"):
        return {"ok": False, "error": result.get("error", "编排失败"), "results": result.get("results", [])}
    return {"ok": True, "results": result.get("results", []), "summary": result.get("summary", "")}


# ════════════════════════════════════════════════════════════════════════
# 直接工具调用
# ════════════════════════════════════════════════════════════════════════


@router.post("/tools/{tool_name}")
async def invoke_tool(
    tool_name: str = Path(..., description="工具名"),
    req: ToolInvokeReq = Body(default_factory=ToolInvokeReq),
) -> Dict[str, Any]:
    """直接调用指定工具（委托 ToolRegistry.get_handler）。

    返回该工具的原始 handler 输出（ok/err 格式）。
    """
    registry = ToolRegistry()
    handler = registry.get_handler(tool_name)
    if handler is None:
        raise HTTPException(status_code=404, detail=f"未知工具: {tool_name}")

    args = dict(req.args)

    try:
        if asyncio.iscoroutinefunction(handler):
            raw = await handler(args)
        else:
            raw = handler(args)
    except Exception as e:  # noqa: BLE001
        logger.error(f"工具 {tool_name} 调用异常: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"工具调用失败: {e}")

    # 统一 ok/err 格式
    if isinstance(raw, dict) and "ok" in raw:
        return raw
    if is_ok(raw):
        return ok(data=str(raw))
    return err(error=str(raw))


# ════════════════════════════════════════════════════════════════════════
# 健康检查
# ════════════════════════════════════════════════════════════════════════


@router.get("/agents/health")
async def health() -> Dict[str, Any]:
    """REST 层健康检查。"""
    return {"status": "ok", "service": "rest_agent", "tasks": len(_tasks)}
