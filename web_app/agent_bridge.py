"""web_app/agent_bridge.py — 完整智能体桥接层 (延迟预热版)

设计决策:
  - WorkAgent 在第一次请求时懒加载 (避免启动卡死)
  - SSE 事件流: start/token/tool_call/tool_result/step/done/error/stream_end
  - 支持 Stop (通过 global flag)
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Dict, List, Optional

sys.path.insert(0, "/Users/leiyuxuan/Desktop/小雷版agent_副本")

logger = logging.getLogger(__name__)


# ── 全局状态 ──
_agent_instance: Any = None
_startup_time: float = 0.0
_stop_flags: Dict[str, bool] = {}  # session_id -> bool


def get_agent() -> Any:
    """懒加载 WorkAgent (第一次调用时预热)"""
    global _agent_instance, _startup_time
    if _agent_instance is None:
        from core.multi_agent_v2.agents.base.work_agent import WorkAgent
        t0 = time.time()
        logger.info("懒加载 WorkAgent...")
        _agent_instance = WorkAgent(
            agent_id="web-global",
            name="WebAgent",
            description="网页版工作代理 (延迟预热版)",
            role="assistant",
        )
        _startup_time = time.time() - t0
        logger.info(f"WorkAgent 预热完成: {_startup_time:.1f}s")
    return _agent_instance


def set_stop_flag(session_id: str, value: bool):
    _stop_flags[session_id] = value


def get_stop_flag(session_id: str) -> bool:
    return _stop_flags.get(session_id, False)


@dataclass
class Session:
    session_id: str
    messages: List[Dict] = field(default_factory=list)
    model: str = ""
    auto_approve: bool = False
    status: str = "idle"  # idle | running | error


class AgentBridge:
    """完整智能体桥接器"""
    
    def __init__(self):
        self._sessions: Dict[str, Session] = {}
        self._bridges: Dict[str, asyncio.Queue] = {}  # session_id -> event queue
    
    def get_or_create(self, session_id: str, **kwargs) -> Session:
        if session_id not in self._sessions:
            self._sessions[session_id] = Session(
                session_id=session_id,
                model=kwargs.get("model", ""),
                auto_approve=kwargs.get("auto_approve", False),
            )
        return self._sessions[session_id]
    
    def get(self, session_id: str) -> Optional[Session]:
        return self._sessions.get(session_id)
    
    def get_bridge(self, session_id: str) -> asyncio.Queue:
        """获取/创建 SSE 事件队列"""
        if session_id not in self._bridges:
            self._bridges[session_id] = asyncio.Queue()
        return self._bridges[session_id]
    
    async def run_task(self, session_id: str, message: str):
        """驱动完整智能体回路, 通过队列推送事件"""
        s = self._sessions.get(session_id)
        if not s:
            return
        
        s.status = "running"
        s.messages.append({"role": "user", "content": message})
        
        q = self.get_bridge(session_id)
        
        try:
            # 懒加载 agent
            agent = get_agent()
            
            # 推事件: 开始
            await q.put({"type": "start", "message": message})
            
            # 调用完整 run_react
            from core.multi_agent_v2.agents.react_core import run_react
            
            # 执行
            result = await run_react(
                task_description=message,
                # 2026-11-24 方案A同源：网页主链路同样取消旧 10 轮硬上限，
                # 与 session_adapter 双引擎 / chat.py 统一到 50 轮。
                max_rounds=50,
                model=s.model or "",
                personality_prompt="",
                agent=agent,
                user_id=session_id,
                session_id=session_id,
            )
            
            # 解析结果
            answer = result.get("answer", "")
            rounds = result.get("rounds", 0)
            success = result.get("success", False)
            
            if success and answer:
                s.messages.append({"role": "assistant", "content": answer})
                await q.put({
                    "type": "done",
                    "answer": answer,
                    "rounds": rounds,
                    "success": True,
                })
            else:
                error = result.get("error", "未知错误")
                await q.put({
                    "type": "error",
                    "message": error,
                    "success": False,
                })
                
        except Exception as e:
            logger.error(f"Agent run error: {e}", exc_info=True)
            await q.put({
                "type": "error",
                "message": f"{type(e).__name__}: {e}",
                "success": False,
            })
        
        finally:
            s.status = "idle"
            await q.put({"type": "stream_end"})
    
    def stop(self, session_id: str) -> bool:
        """请求停止 (下一轮检查)"""
        set_stop_flag(session_id, True)
        return True
    
    def regenerate(self, session_id: str) -> Optional[str]:
        """获取最后一条 user 消息用于重生成"""
        s = self._sessions.get(session_id)
        if not s:
            return None
        for m in reversed(s.messages):
            if m.get("role") == "user" and not str(m.get("content", "")).startswith("/"):
                return m["content"]
        return None


# 全局实例
bridge = AgentBridge()
