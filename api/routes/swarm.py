"""群 swarm POST /api/groups/{gid}/swarm 端点（BOT 大圈 T6, 接线位预留）。

默认**不注册**到 main app（与 T6 任务规格一致：接线由协调方在 T4 合入后另派）。
本文件提供两个 FastAPI router 函数，协调方合入时按需在 main.py 引入：

  from api.routes.swarm import router as swarm_router
  app.include_router(swarm_router)  # ← 合入时才加这行（T4 完成后）

端点语义（对照 core.group.swarm）：
  POST /api/groups/{gid}/swarm
    req: {topic?, workers, verifier_sid, idempotency_key?}
    - 无 topic（群定义 + 请求都没有）→ 400（SwarmNoTopicError）
    - env XIAOLEI_GROUP_SWARM != 1 → 403（SwarmEnvDisabledError）
    - 群不存在 → 404
    - 成功 → 200 + {ok, gate, missing, worker_sids, verifier_sid, synthesizer_sid,
                    idempotency_key, facts, conclusion?}
    - verifier blocked → 200 + {ok: false, blocked: true, gate: "blocked", missing: [...]}

同步 def → FastAPI 线程池执行（同 group.py 路由，不阻塞事件循环）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.group import store as group_store
from core.group import swarm as group_swarm

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["groups-swarm"])


class SwarmReq(BaseModel):
    topic: Optional[str] = None
    workers: List[str]
    verifier_sid: str
    idempotency_key: Optional[str] = None


@router.post("/groups/{gid}/swarm")
def post_swarm(gid: str, req: SwarmReq) -> Dict[str, Any]:
    """POST /api/groups/{gid}/swarm — 跑一轮群 swarm（分期 1 顺序跑）。"""
    if group_store.get_group(gid) is None:
        raise HTTPException(status_code=404, detail="群不存在")
    try:
        return group_swarm.run_swarm(
            gid,
            req.topic,
            req.workers,
            req.verifier_sid,
            idempotency_key=req.idempotency_key,
        )
    except group_swarm.SwarmNoTopicError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except group_swarm.SwarmEnvDisabledError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError:
        raise HTTPException(status_code=404, detail="群不存在")


class SwarmResumeReq(BaseModel):
    idempotency_key: str


@router.post("/groups/{gid}/swarm/resume")
def post_swarm_resume(gid: str, req: SwarmResumeReq) -> Dict[str, Any]:
    """POST /api/groups/{gid}/swarm/resume — 崩溃恢复（按黑板事实跳过已完成节点）。"""
    if group_store.get_group(gid) is None:
        raise HTTPException(status_code=404, detail="群不存在")
    try:
        return group_swarm.swarm_resume(gid, req.idempotency_key)
    except group_swarm.SwarmEnvDisabledError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


__all__ = ["router", "SwarmReq", "SwarmResumeReq"]
