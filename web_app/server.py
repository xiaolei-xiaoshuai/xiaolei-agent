"""web_app/server.py — 完整智能体接入版 (预热架构)

架构:
  - 启动时预加载 WorkAgent (慢但一次性)
  - SSE 事件流: start/token/tool_call/tool_result/step/done/error/stream_end
  - REST API: 会话 CRUD + chat/stop/regenerate/patch
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from typing import Dict, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

sys.path.insert(0, "/Users/leiyuxuan/Desktop/小雷版agent_副本")

from web_app.agent_bridge import bridge, get_agent

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("web_app")

app = FastAPI(title="小雷 Web Agent (完整版·预热)", version="0.3")

# ── 命令面板 ──
COMMANDS = [
    {"cmd": "/help", "desc": "查看可用命令", "category": "general"},
    {"cmd": "/clear", "desc": "清空上下文", "category": "session"},
    {"cmd": "/fork", "desc": "从当前消息分叉", "category": "session"},
    {"cmd": "/compact", "desc": "压缩上下文", "category": "session"},
    {"cmd": "/tools", "desc": "列出可用工具", "category": "config"},
    {"cmd": "/plugins", "desc": "查看插件", "category": "config"},
    {"cmd": "/model", "desc": "切换模型", "category": "config"},
]


# ── 请求模型 ──
class ChatReq(BaseModel):
    message: str
    slash: bool = False


class PatchReq(BaseModel):
    model: str = ""
    auto_approve: Optional[bool] = None


class NewSessionReq(BaseModel):
    model: str = ""
    auto_approve: bool = False


# ── SSE 事件流 ──
async def sse_generator(session_id: str):
    """SSE 事件流生成器"""
    q = bridge.get_bridge(session_id)
    
    yield "retry: 3000\n\n"
    
    while True:
        try:
            ev = await asyncio.wait_for(q.get(), timeout=30)
            payload = json.dumps(ev, ensure_ascii=False)
            yield f"event: {ev.get('type', 'message')}\ndata: {payload}\n\n"
            if ev.get("type") in ("done", "error", "stream_end"):
                break
        except asyncio.TimeoutError:
            yield ": keepalive\n\n"


# ── 路由 ──
@app.get("/api/health")
def health():
    startup = get_agent.__globals__.get('_startup_time', 0)
    return {
        "ok": True,
        "sessions": len(bridge._sessions),
        "agent_warmed": startup > 0,
        "warmup_time": f"{startup:.1f}s" if startup > 0 else "N/A",
    }


@app.get("/api/commands")
def commands():
    return COMMANDS


@app.get("/api/sessions")
def list_sessions():
    return [s.__dict__ for s in bridge._sessions.values()]


@app.post("/api/sessions")
def create_session(req: NewSessionReq):
    sid = uuid.uuid4().hex[:8]
    s = bridge.get_or_create(sid, model=req.model, auto_approve=req.auto_approve)
    return s.__dict__


@app.get("/api/sessions/{sid}")
def get_session(sid: str):
    s = bridge.get(sid)
    if not s:
        raise HTTPException(404, "不存在")
    return s.__dict__


@app.post("/api/sessions/{sid}/chat")
async def chat(sid: str, req: ChatReq):
    """发送消息 (slash 命令不进 LLM)"""
    s = bridge.get(sid)
    if not s:
        raise HTTPException(404, "不存在")
    
    if req.slash:
        # 斜杠命令消化
        return await handle_slash(s, req.message)
    
    if s.status == "running":
        raise HTTPException(409, "正在运行中")
    
    # 启动后台任务
    asyncio.create_task(bridge.run_task(sid, req.message))
    
    return {"started": True, "sid": sid}


@app.get("/api/sessions/{sid}/events")
async def events(sid: str):
    """SSE 事件流"""
    s = bridge.get(sid)
    if not s:
        raise HTTPException(404, "不存在")
    
    return StreamingResponse(
        sse_generator(sid),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"}
    )


@app.post("/api/sessions/{sid}/stop")
def stop(sid: str):
    """停止运行"""
    if bridge.stop(sid):
        return {"stopped": True}
    raise HTTPException(404, "不存在")


@app.post("/api/sessions/{sid}/regenerate")
async def regenerate(sid: str):
    """重新生成最后一条回复"""
    s = bridge.get(sid)
    if not s:
        raise HTTPException(404, "不存在")
    
    if s.status == "running":
        raise HTTPException(409, "正在运行中")
    
    last_msg = bridge.regenerate(sid)
    if not last_msg:
        raise HTTPException(400, "无可重新生成的消息")
    
    # 截断到最后一条 user 消息
    idx = -1
    for i, m in enumerate(s.messages):
        if m.get("role") == "user" and not str(m.get("content", "")).startswith("/"):
            idx = i
    if idx >= 0:
        s.messages = s.messages[:idx + 1]
    
    # 重新启动
    asyncio.create_task(bridge.run_task(sid, last_msg))
    return {"regenerated": True}


@app.post("/api/sessions/{sid}/patch")
def patch_session(sid: str, req: PatchReq):
    """运行时修改"""
    s = bridge.get(sid)
    if not s:
        raise HTTPException(404, "不存在")
    
    if req.model:
        s.model = req.model
    if req.auto_approve is not None:
        s.auto_approve = req.auto_approve
    
    return s.__dict__


@app.post("/api/sessions/{sid}/approve")
def approve(sid: str, tool_call_id: str, decision: str = "allow"):
    """审批工具调用 (占位, 完整系统由中间件处理)"""
    return {"approved": True, "tool_call_id": tool_call_id, "decision": decision}


# ── 辅助 ──
def _models_available() -> list:
    """可选模型列表 — 单一来源 core.project_config（全局 + 项目覆盖）。"""
    try:
        from core.project_config import load_app_config
        cfg = load_app_config()
        return cfg.get("llm", {}).get("supported_models", [])
    except Exception:
        return []


def _switch_session_model(s, target: str) -> str:
    """会话级 + 全局持久化双写, 并同步热切换 LLM 后端。"""
    s.model = target
    try:
        from core.engine.model_store import save_selection
        from core.engine.llm_backend import get_llm_router
        save_selection(target, "")
        switched = bool(get_llm_router().switch_model(target))
        if not switched:
            return f"模型已设为: {target} (本会话生效; 后端档案切换失败, 请查日志)"
        return f"模型已切到: {target} (本会话即时生效 + 已持久化)"
    except Exception as e:
        log.warning("模型持久化/热切换失败: %s", e)
        return f"模型已设为: {target} (仅本会话; 持久化失败: {e})"


async def handle_slash(s, raw: str):
    """消化斜杠命令"""
    name, _, arg = raw.strip().lstrip("/").partition(" ")
    name = name.lower()

    if name in {"", "help"}:
        return {"notice": "\n".join(f"{c['cmd']}  —  {c['desc']}" for c in COMMANDS)}
    elif name == "clear":
        s.messages = []
        return {"cleared": True}
    elif name == "compact":
        # 真实压缩: 7 层 compactor 对当前会话消息强制执行 (force=True)
        try:
            from core.memory.context_compactor import get_compactor
            compactor = get_compactor()
            before = len(s.messages)
            s.messages = compactor.compact(s.messages, force=True)
            saved = before - len(s.messages)
            return {"notice": f"已压缩会话上下文: 消息 {before} → {len(s.messages)} (减少 {max(0, saved)} 条)"}
        except Exception as e:
            return {"notice": f"压缩失败: {e}"}
    elif name == "tools":
        try:
            from core.tool_registry import get_tool_registry
            reg = get_tool_registry()
            tools = list(reg.get_all_tools().keys()) if reg else []
            return {"notice": f"可用工具: {', '.join(tools[:30])}"}
        except Exception as e:
            return {"notice": f"工具查询失败: {e}"}
    elif name == "plugins":
        try:
            from core.plugin_registry import get_plugin_manager
            mgr = get_plugin_manager()
            manifests = mgr.discover(force=False)
            activated = set(mgr._activated.keys())
            if not manifests:
                return {"notice": "当前无已发现的插件 (plugins/ 与 ~/.xiaolei/plugins 均为空)"}
            lines = [
                f"  {'✅' if n in activated else '⏸'} {n} v{m.version} — {m.description or m.source}"
                for n, m in sorted(manifests.items())
            ]
            return {"notice": f"插件 ({len(manifests)} 发现, {len(activated & set(manifests))} 激活):\n" + "\n".join(lines)}
        except Exception as e:
            return {"notice": f"插件查询失败: {e}"}
    elif name == "model":
        models = _models_available()
        if not arg:
            return {"notice": f"当前模型: {s.model or '默认'}\n可用: {', '.join(models) or '未知'}"}
        target = arg.strip()
        return {"notice": _switch_session_model(s, target)}
    elif name == "fork":
        # 分叉: 复制当前会话消息到新会话 (快照)
        new_sid = uuid.uuid4().hex[:8]
        import copy as _copy
        new_s = bridge.get_or_create(new_sid, model=s.model, auto_approve=s.auto_approve)
        new_s.messages = _copy.deepcopy(s.messages)
        return {"notice": f"已分叉会话: {new_sid} (继承 {len(s.messages)} 条消息, 模型 {s.model or '默认'})", "new_sid": new_sid}

    # 未知命令不再静默: 回显可用命令列表
    known = " ".join(c["cmd"] for c in COMMANDS)
    return {"notice": f"未知命令 /{name}。可用命令: {known}"}


# ── 启动入口 ──
def main():
    import uvicorn
    port = 8322
    log.info(f"启动: http://127.0.0.1:{port}")
    log.info(f"预热 Agent (首次调用将触发...)")
    uvicorn.run(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
