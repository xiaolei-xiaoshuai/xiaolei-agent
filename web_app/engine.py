"""web_app/engine.py — 网页版 agent 的轻 ReAct 引擎 (SSE 事件流 + 审批门)

为什么不用 react_core: 那条链冷启要发现 MCP 服务器, 头less 会拖久卡住 SSE。
这里照 penguin "薄模型层" 思路, 直接走已验证可调的 GLMBackend(Agnes) 流式接口:

    LLM(流式 tools) → 有 tool_call 就执行(危险工具走审批门) → 结果回填 → 再跑 LLM
    直到模型不再要工具或到 max_rounds。

事件流 (yield dict, server 端逐条 SSE 推给前端):
  {"type":"token","text":...}            流式正文
  {"type":"reasoning","text":...}        思考块 (Agnes 走 reasoning_content)
  {"type":"tool_call","id","name","args"} 模型要调工具
  {"type":"tool_result","id","name","output","needs_approval"?}
  {"type":"approval_request","id","name","args"}  需人工审批
  {"type":"approval_decision","id","decision"}
  {"type":"round","n"}                   轮次标记
  {"type":"done","answer","rounds","success"}  success=False = 轮次耗尽/手动停止, 非真完成
  {"type":"error","message"}
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any, AsyncGenerator, Dict, List, Optional

from .tools import TOOL_SCHEMAS, execute_tool, needs_approval

logger = logging.getLogger(__name__)

# 2026-11-24: 对齐方案A（react_core RunContext 默认 50 轮），取消旧 8 轮硬上限。
# 严格模式轻引擎没有 react_core 的 goal-round 续轮/stall guard，轮次耗尽按失败如实上报，
# 不再套「✅ 任务完成」。
DEFAULT_MAX_ROUNDS = 50


def _get_backend():
    # P0-2: 走共享 GLMBackend 单例 (同一 RateLimiter + 全局 429 冷却窗口),
    # 不再直接 GLMBackend() (独立限流器, 聚合上限放大 → 惊群根因之一)
    from core.engine.llm_backend import get_llm_backend
    return get_llm_backend()


def _ensure_args_string(args: Any) -> str:
    """OpenAI 要求 tool_call.function.arguments 是 JSON 字符串。

    Agnes/OpenRouter 流式累积出来的 arguments 可能已是 JSON 字符串, 也可能是 dict。
    dict → dump 成字符串; str → 原样(别再 dumps 一层, 否则回传 OpenAI 报 400
    "arguments must be a JSON object")。
    """
    if isinstance(args, str):
        s = args.strip()
        return s if s else "{}"
    if args is None:
        return "{}"
    try:
        return json.dumps(args, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return "{}"


class ApprovalGate:
    """审批门 — 危险工具挂起, 等客户端 POST 决定。per-session 一个 dict[tool_call_id -> Future]。"""

    def __init__(self, timeout: float = 120.0):
        self._pending: Dict[str, Any] = {}
        self._timeout = timeout

    @property
    def timeout(self) -> float:
        """审批等待上限（秒）；run_agent 超时按拒绝处理。"""
        return self._timeout

    def request(self, tool_call_id: str, name: str, args: dict) -> Any:
        """登记一个待审批工具调用, 返回可 await 的 Future (resolve 为 allow: bool)。"""
        import asyncio
        loop = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            raise RuntimeError(
                "ApprovalGate.request 必须在运行中的事件循环里调用"
                "（守卫/测试先 asyncio.run 再调）"
            )
        fut = loop.create_future()
        self._pending[tool_call_id] = fut
        return fut

    def decide(self, tool_call_id: str, decision: str) -> bool:
        fut = self._pending.get(tool_call_id)
        if fut is None or fut.done():
            return False
        fut.set_result(decision == "allow")
        return True


async def run_agent(
    messages: List[Dict[str, Any]],
    *,
    max_rounds: int = 0,
    model: str = "",
    system: str = "",
    approval: Optional[ApprovalGate] = None,
    auto_approve: bool = False,
    stop_check=None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """跑一轮(可多轮)ReAct, 逐事件 yield。messages 是 OpenAI 风格, 会被就地追加。

    stop_check: 可选无参回调, 返回 True 则在下一轮边界停止 (Stop 按钮)。
    """
    max_rounds = max_rounds or DEFAULT_MAX_ROUNDS
    backend = _get_backend()

    if system:
        messages.insert(0, {"role": "system", "content": system})

    import asyncio

    for round_n in range(1, max_rounds + 1):
        # Stop 按钮在轮边界生效: 点过一次就停, 不再发起新 LLM 调用
        if stop_check is not None:
            try:
                if stop_check():
                    yield {"type": "done", "answer": "(已手动停止)", "rounds": round_n - 1,
                           "stopped": True, "success": False}
                    return
            except Exception:  # noqa: BLE001
                pass
        yield {"type": "round", "n": round_n}

        q: "asyncio.Queue" = asyncio.Queue()

        def on_text(chunk: str):
            # 同步回调 — llm_backend 直接调用(非 await), 不能是 async。
            # 塞进共享队列, 下方主循环边跑 LLM 边消费。
            try:
                q.put_nowait({"type": "token", "text": chunk})
            except Exception:
                pass

        response_task = asyncio.create_task(backend.chat_structured_stream(
            messages, model=model or None, tools=TOOL_SCHEMAS, on_text=on_text,
        ))

        # 消费 q 直到 LLM 任务完成
        done = False
        while not done:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=0.2)
                yield ev
            except asyncio.TimeoutError:
                if response_task.done():
                    # 排空剩余 token
                    while not q.empty():
                        yield q.get_nowait()
                    break

        resp = await response_task
        if getattr(resp, "is_mock", False):
            yield {"type": "error", "message": f"LLM 不可用(全挂占位): {resp.content[:200]}"}
            return

        # 先把本轮 assistant 文本收进消息历史
        assistant_msg: Dict[str, Any] = {"role": "assistant", "content": resp.content or ""}
        if resp.tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "id": tc.get("id") or uuid.uuid4().hex[:12],
                    "type": "function",
                    "function": {
                        "name": tc["function"]["name"],
                        "arguments": _ensure_args_string(tc["function"].get("arguments")),
                    },
                }
                for tc in resp.tool_calls
            ]
        messages.append(assistant_msg)

        # 没有工具调用 → 本轮即最终答复, 结束
        if not resp.tool_calls:
            yield {"type": "done", "answer": resp.content, "rounds": round_n, "success": True}
            return

        # 逐个工具: 危险工具先审批门
        for tc in resp.tool_calls:
            name = tc["function"]["name"]
            raw_args = tc["function"].get("arguments")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                if not isinstance(args, dict):
                    args = {"_raw": raw_args}
            except Exception:
                args = {"_raw": raw_args}

            tc_id = tc.get("id") or uuid.uuid4().hex[:12]
            yield {"type": "tool_call", "id": tc_id, "name": name, "args": args}

            approved = True
            if needs_approval(name):
                if auto_approve:
                    approved = True
                    yield {"type": "approval_decision", "id": tc_id, "decision": "auto"}
                elif approval is not None:
                    fut = approval.request(tc_id, name, args)
                    yield {"type": "approval_request", "id": tc_id, "name": name, "args": args}
                    try:
                        # M1.6b: 审批门必须带超时——session_adapter 严格模式下用户不点
                        # 卡片时 agent 不能永久挂起（旧 await fut 无界），超时按拒绝
                        # 处理，模型拿到 [用户拒绝] 自行换路。
                        approved = await asyncio.wait_for(fut, timeout=approval._timeout)
                        yield {"type": "approval_decision", "id": tc_id,
                               "decision": "allow" if approved else "deny"}
                    except asyncio.TimeoutError:
                        approved = False
                        yield {"type": "approval_decision", "id": tc_id,
                               "decision": "deny", "reason": "approval timeout"}
                    except Exception as e:  # noqa: BLE001
                        approved = False
                        yield {"type": "approval_decision", "id": tc_id, "decision": "deny",
                               "reason": str(e)}
                else:
                    approved = False
                    yield {"type": "approval_decision", "id": tc_id, "decision": "deny",
                           "reason": "no approval gate"}

            if approved:
                out = execute_tool(name, args)
                yield {"type": "tool_result", "id": tc_id, "name": name, "output": out[:20000]}
                messages.append({"role": "tool", "tool_call_id": tc_id, "content": out[:20000]})
            else:
                deny_msg = f"[用户拒绝] 工具 {name} 未被批准执行, 请换安全的方式或询问用户。"
                yield {"type": "tool_result", "id": tc_id, "name": name,
                       "output": deny_msg, "denied": True}
                messages.append({"role": "tool", "tool_call_id": tc_id, "content": deny_msg})

        # 继续下一轮

    # 轮次耗尽 = 真失败（success=False），由 session_adapter 如实显示，不许假完成。
    yield {"type": "done", "answer": "(达到最大轮次, 未得出最终答复)",
           "rounds": max_rounds, "success": False}
