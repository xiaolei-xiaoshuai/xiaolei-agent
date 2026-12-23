"""session_adapter.py — 为小雷版agent添加session/SSE接口层"""
import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["sessions"])

# ── 内存会话存储 ──
_sessions: Dict[str, Dict[str, Any]] = {}
_queues: Dict[str, asyncio.Queue] = {}
_tasks: Dict[str, asyncio.Task] = {}  # sid → 在飞的 _run_agent task（stop 真取消用）
_gates: Dict[str, Any] = {}  # sid → ApprovalGate（M1.6b 审批门模式，approve 端点解析）

# 2026-11-24 方案A同源：真核路径显式轮次对齐 react_core RunContext 默认 50 轮，
# 轻引擎走 web_app.engine.DEFAULT_MAX_ROUNDS（同为 50），取消旧 8/10 轮硬上限。
REACT_CORE_MAX_ROUNDS = 50


def _ui_user_id() -> str:
    """账本/记忆 user_id 归口 CLI 口径（AGENT_USER_ID env / default_user, 同 cli/enhanced_cli.py:297）。

    2026-10-24 跨端查不到问题: 旧 user_id=sid 把 UI 会话账本散进 history/{sid}/
    独立子目录, CLI（default_user）永远看不见 UI 对话, 跨回合记忆也不互通。
    现归口 user_id, session_id 保留 UI 会话 id（账本行自带字段）→ CLI 的 ledger
    搜索/回看按 session_id 分组即可看到全部 UI 对话。
    """
    return os.environ.get("AGENT_USER_ID", "default_user")


def _sessions_file():
    """UI 会话持久化文件 state_dir()/ui_sessions.json。

    state_dir 每次调用时解析（测试 hermetic 的 XIAOLEI_STATE_DIR 覆盖即时生效,
    勿在 import 期固化——同 plugin 懒解析教训）。
    """
    from core.paths import state_dir

    return state_dir() / "ui_sessions.json"


def _persist_sessions() -> None:
    """全部 UI 会话落盘（8001 重启不丢会话）。status 一律存 idle（在飞任务随进程死）。

    持久化是增强, 失败静默——绝不阻塞 chat/stop 主流程。
    """
    try:
        p = _sessions_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        rows = {sid: {**s, "status": "idle"} for sid, s in _sessions.items()}
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except Exception:  # noqa: BLE001
        pass


def _ui_tool_steps_file(sid: str):
    """UI 轻引擎会话步骤库 state_dir()/ui_tool_steps/{sid}.jsonl。

    轻引擎不写 core 账本 → 工具步骤只能靠 live SSE; 而 8801 网关的 /events
    长连接会被静默掐断（EventSource 不重连）→ live 步骤全丢。轻引擎在 tool_result
    时把完成步追加到此文件, 前端 /tool-steps 即可按会话回放（extensions 优先读它）。
    state_dir 每次调用懒解析（同 _sessions_file, 测试 XIAOLEI_STATE_DIR 即时生效）。
    """
    from core.paths import state_dir

    return state_dir() / "ui_tool_steps" / f"{sid}.jsonl"


def _gc_ui_tool_steps(now: Optional[float] = None, max_files: int = 64,
                      max_age_days: int = 30) -> int:
    """步库 GC（2026-10-25, 遗留小项③收口）: 清 state_dir()/ui_tool_steps/ 旧文件。

    规则: ① mtime 超过 max_age_days 的文件先删（无论总数）; ② 剩余文件超
    max_files 时按 mtime 升序淘汰最旧的。返回删除数。目录不存在/非 *.jsonl
    一律静默（GC 是增强, 绝不阻塞事件流）。
    """
    removed = 0
    try:
        from core.paths import state_dir

        d = state_dir() / "ui_tool_steps"
        if not d.is_dir():
            return 0
        now = now if now is not None else time.time()
        cutoff = now - max_age_days * 86400
        entries = [p for p in d.iterdir() if p.is_file() and p.name.endswith(".jsonl")]
        entries.sort(key=lambda p: p.stat().st_mtime)
        for p in entries:
            mtime = p.stat().st_mtime
            stale = mtime < cutoff
            if not stale and len(entries) - removed > max_files:
                stale = True  # 容量线: 最旧超额的也删
            if stale:
                p.unlink(missing_ok=True)
                removed += 1
    except Exception:  # noqa: BLE001
        pass
    return removed


_UI_STEPS_GC_INTERVAL = 600.0  # 秒: append 节流, 600s 内最多 GC 一次
_last_ui_steps_gc = 0.0


def _append_tool_step(sid: str, step: Dict[str, Any]) -> None:
    """把一个完成的工具步追加进会话步库。落盘是增强, 失败静默——绝不阻塞事件流。"""
    global _last_ui_steps_gc
    now = time.time()
    if now - _last_ui_steps_gc >= _UI_STEPS_GC_INTERVAL:
        _last_ui_steps_gc = now
        try:
            _gc_ui_tool_steps(now=now)
        except Exception:  # noqa: BLE001
            pass
    try:
        p = _ui_tool_steps_file(sid)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(step, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _restore_sessions() -> None:
    """启动时加载持久化 UI 会话（内存已有优先; status 全归 idle, 在飞状态不可恢复）。"""
    try:
        p = _sessions_file()
        if not p.exists():
            return
        rows = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(rows, dict):
            return
        for sid, s in rows.items():
            if not isinstance(s, dict) or sid in _sessions:
                continue
            s = dict(s)
            s["status"] = "idle"
            s.setdefault("messages", [])
            s.setdefault("model", "default")
            s.setdefault("auto_approve", True)
            s.setdefault("created", 0.0)
            s.setdefault("updated", s.get("created"))
            s.setdefault("hidden", False)  # 2026-11-25: 旧 ui_sessions.json 无 hidden 键 → 恢复为可见
            _sessions[sid] = s
    except Exception:  # noqa: BLE001
        pass


_restore_sessions()  # 模块加载即恢复（测试 hermetic: XIAOLEI_STATE_DIR=tmp, 无文件秒退）


def _compact_json(args: Any, limit: int = 300) -> str:
    """工具参数 → 紧凑摘要（审批卡 args_digest）。"""
    try:
        s = json.dumps(args, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        s = str(args)
    return s[:limit]


def _risk_digest(name: str, args: Any) -> str:
    """审批卡风险摘要：一句话说清这次调用为什么要人拍板。"""
    a = args if isinstance(args, dict) else {}
    if name == "run_shell":
        return f"危险: 将执行 shell 命令 {str(a.get('command', ''))[:120]}"
    if name == "write_file":
        return f"危险: 将写入文件 {str(a.get('path', ''))[:120]}"
    return f"危险工具 {name} 需要审批"


class SessionReq(BaseModel):
    model: str = ""
    # 2026-12-02: 新会话默认真核 —— 与 _restore_sessions 的 setdefault(True) 及
    # 前端 XlbShell.createSession({auto_approve:true}) 对齐。轻引擎只有基础文件工具,
    # 看不到 computer_*/browser_* 自动化工具；默认真核让网页端开箱即有自动化能力。
    auto_approve: bool = True
    bot: str = ""


class ChatReq(BaseModel):
    message: str
    slash: bool = False


class PatchReq(BaseModel):
    model: str = ""
    auto_approve: Optional[bool] = None
    bot: Optional[str] = None  # 2026-10-30 批 17 B1: None=不改动; ""=清空归小雷桶
    hidden: Optional[bool] = None  # 2026-11-25: UI 隐藏旗（隐藏≠删除; None=不改动, True=隐藏, False=恢复）


# 空闲订阅驻留（2026-10-25）：无活跃执行队列时旧实现立即关闭 → 浏览器
# EventSource 按 retry 3s 风暴重连（8001 日志 07:38 四连 3s 间隔），live 事件
# 全靠前端轮询兜底。现空闲时驻留等待，执行一开队列（POST /chat 新建）就无缝
# 接管 live 流；上限/心跳参数化以便测试跑快。
_SSE_WAIT_QUEUE_S = 600       # 空闲订阅最长驻留（10 分钟）
_SSE_KEEPALIVE_EVERY_S = 30   # 驻留期间 keepalive 心跳间隔
_SSE_POLL_INTERVAL_S = 1      # 驻留期间查队列轮询间隔


async def sse_generator(sid: str):
    """SSE 事件流"""
    q = _queues.get(sid)
    if not q:
        # 无活跃执行队列：驻留订阅等待，而非立即关闭（避免 EventSource 重连风暴）
        waited = 0
        while not q:
            if waited >= _SSE_WAIT_QUEUE_S:
                yield 'data: {"type":"error","message":"无活跃执行，等待超时"}\n\n'
                return
            await asyncio.sleep(_SSE_POLL_INTERVAL_S)
            waited += 1
            q = _queues.get(sid)
            if waited % _SSE_KEEPALIVE_EVERY_S == 0:
                yield ": keepalive\n\n"

    yield "retry: 3000\n\n"
    
    while True:
        try:
            ev = await asyncio.wait_for(q.get(), timeout=30)
            yield f'data: {json.dumps(ev, ensure_ascii=False)}\n\n'
            if ev.get("type") in ("done", "error", "stream_end"):
                break
        except asyncio.TimeoutError:
            yield ": keepalive\n\n"


@router.get("/health")
def health():
    return {"ok": True, "sessions": len(_sessions), "backend": "小雷版agent v3.4.0"}


@router.get("/commands")
def commands():
    """旧兼容入口（前端消费者 = 0, 2026-10-25 全仓 grep 确认）: 与 /extensions/ui-commands
    返回同一份 UI_COMMANDS 单源, 不留"恒返 [] 的死端点"（旧实现是第二来源隐患）。"""
    return list_ui_commands()


@router.get("/sessions")
def list_sessions():
    # 2026-11-25: hidden 旗归一（老会话无键 → 默认可见）; 仍返回全部会话（含 hidden）,
    # 过滤在前端壳做——非 UI 消费者（CLI/子代理/编排/task-continuation）契约不受影响。
    out = []
    for k, v in _sessions.items():
        row = dict(v)
        row.setdefault("hidden", False)
        out.append({"id": k, **row})
    return out


@router.post("/sessions")
def create_session(req: SessionReq):
    sid = uuid.uuid4().hex[:8]
    now = time.time()
    _sessions[sid] = {
        "messages": [],
        "model": req.model or "default",
        "auto_approve": req.auto_approve,
        "status": "idle",
        "created": now,
        "updated": now,  # 2026-10-24: 最近写入时间（前端"最近会话"排序; 旧快照无 ts 时前端 fallback created）
        "title": "",  # 2026-10-26 批 C: 会话标题（/title 可设; 首条用户消息自动回填; 旧快照无此键前端 fallback 未命名）
        "bot": req.bot,  # 2026-10-30 批 17 B1: 归属 bot（空串=小雷桶），JS 编排快照按 bot 分工作区
        "hidden": False,  # 2026-11-25: UI 隐藏旗（隐藏≠删除; ledger/ui_tool_steps 不受影响; 默认 False=可见）
    }
    # 2026-12-10 P1 权限映射: 归属 bot 档案权限倾向「ask」（先问我）→ 新会话缺省严格模式
    # （auto_approve=False, 轻引擎 + 审批门）; full/auto/edits/未设置/归档 bot → 保持前端缺省。
    # 会话期用户 /patch 显式切换仍优先（patch 直写 s["auto_approve"], 不被回合装配覆盖）。
    if req.bot:
        try:
            from api.routes.bots import bot_strict_mode
            if bot_strict_mode(req.bot):
                _sessions[sid]["auto_approve"] = False
        except Exception:  # noqa: BLE001
            pass
    _queues[sid] = asyncio.Queue()
    _persist_sessions()
    return {"id": sid, **_sessions[sid]}


@router.get("/sessions/{sid}")
def get_session(sid: str):
    s = _sessions.get(sid)
    if not s:
        raise HTTPException(404, "会话不存在")
    row = dict(s)
    row.setdefault("hidden", False)  # 2026-11-25: 与 list_sessions 同口径——hidden 键恒在（老会话无键默认可见）
    return {**row, "id": sid}


@router.post("/sessions/{sid}/chat")
async def chat(sid: str, req: ChatReq):
    """发送消息到agent"""
    s = _sessions.get(sid)
    if not s:
        raise HTTPException(404, "会话不存在")
    
    if s["status"] == "running":
        raise HTTPException(409, "正在运行中")

    # 新回合重建队列：上一回合残留的 done/stream_end 会让新订阅者
    # (EventSource 重连后的 generator) 读到 stream_end 立即断流，
    # 本回合事件永远读不到 (E2E 第二轮实测根因)。旧订阅已随上回合
    # 终结事件退出 generator，换新 Queue 无副作用。
    q = asyncio.Queue()
    _queues[sid] = q

    # 推送开始事件
    await q.put({"type": "start", "message": req.message})
    
    # 2026-10-26 批 C: 首条非 slash 用户消息自动回填会话标题（/title 可改）— 挪到 append 前, 保证 append 后 4 行内落盘（回归窗口守卫）
    if not (s.get("title") or "").strip() and not req.message.lstrip().startswith("/"):
        s["title"] = req.message.strip().splitlines()[0][:24]
    # 保存用户消息（2026-10-26 批 A: 补 ts, 前端聊天列日期分隔/时间戳数据源; 旧快照无 ts 时降级不显）
    s["messages"].append({"role": "user", "content": req.message, "ts": time.time()})
    s["updated"] = time.time()
    s["status"] = "running"
    _persist_sessions()

    # 启动后台任务（登记到 _tasks，stop 端点真取消）
    task = asyncio.create_task(_run_agent(sid, req.message, q, slash=req.slash))
    _tasks[sid] = task
    task.add_done_callback(lambda t: _agent_task_done(sid, t))

    return {"started": True, "sid": sid}


# ── UI 快捷命令（2026-10-25: 聊天输入框 `/` 弹菜单, headless 分派不进 LLM 引擎）──
# 单源: UI_COMMANDS 是"哪些 /cmd 在 UI 可执行"的唯一权威, GET /sessions/commands
# 读它, 前端弹菜单渲染它。handler 全部复用 api/extensions 数据源函数（不造第二来源）;
# 未列入的命令在 CLI 有但 headless 不可执行（/run /clear-session 等需 REPL 态）,
# 发过来给 /help 文案兜底。

def _cmd_help(s, rest: str = "") -> str:
    lines = ["**UI 快捷命令** — 聊天输入框敲 `/` 弹菜单, 选中直接执行（不占 LLM 回合）", ""]
    for c in UI_COMMANDS:
        ex = f" · 例: `{c['example']}`" if c.get("example") else ""
        tag = " · ⚡LLM 任务" if c.get("engine") else ""
        lines.append(f"- `/{c['name']}` — {c['desc']}{ex}{tag}")
    lines.append("")
    lines.append("⚡ LLM 任务类命令带任务文本时转发引擎执行（会话 auto_approve 决定轻引擎/真核）。")
    lines.append("（/save /skill /show 等带终端副作用或 REPL 态的命令, Web 端给等价提示）")
    return "\n".join(lines)


def _cmd_status(s, rest: str = "") -> str:
    from api.extensions import dashboard

    d = dashboard()
    llm = d.get("llm_calls_24h") or {}
    return (
        f"**状态** 今日会话 {d.get('sessions_today', 0)} / 累计 {d.get('sessions_total', 0)}\n"
        f"工具调用 24h: {d.get('tool_calls_24h', 0)} · LLM 24h: {llm.get('ok', 0)} 成功 / {llm.get('fail', 0)} 失败"
    )


def _cmd_tools(s, rest: str = "") -> str:
    from api.extensions import list_tools

    d = list_tools()
    names = ", ".join(t["name"] for t in d.get("tools", [])[:60])
    more = "" if len(d.get("tools", [])) <= 60 else f" …共 {d['total']} 个"
    out = (f"**工具表** 内置 {d.get('builtin_count', 0)} / MCP {d.get('mcp_count', 0)} / "
           f"插件 {d.get('total', 0) - d.get('builtin_count', 0) - d.get('mcp_count', 0)}\n{names}{more}")
    if d.get("note"):
        out += f"\n⚠️ {d['note']}"
    return out


def _cmd_mcp(s, rest: str = "") -> str:
    from api.extensions import list_mcp

    d = list_mcp()
    if not d.get("servers"):
        return "⚠️ 没有已配置的 MCP server（唯一来源: ~/.xiaolei/plugins/ 插件）"
    lines = [f"**MCP server × {d['total']}**"]
    for r in d["servers"]:
        tc = r.get("tool_count")
        lines.append(f"- {r['name']} · {r.get('transport','?')} · tools={tc if tc is not None else '—'}"
                     + (f" · {r['description'][:40]}" if r.get("description") else ""))
    return "\n".join(lines)


def _cmd_model(s, rest: str = "") -> str:
    from api.extensions import list_providers

    d = list_providers()
    lines = [f"**LLM provider × {d['total']}**"]
    for r in d.get("providers", []):
        mark = "✅" if r.get("available") else "⛔"
        lines.append(f"- {mark} {r.get('display_name') or r.get('name')}"
                     + (f" · 默认 {r['default_model']}" if r.get("default_model") else ""))
    return "\n".join(lines)


def _cmd_plugin(s, rest: str = "") -> str:
    from api.extensions import list_plugins

    d = list_plugins()
    if not d.get("plugins"):
        return "⚠️ 没有已发现插件" + (f"（{d.get('note','')}）" if d.get("note") else "")
    lines = [f"**插件 × {d['total']}**"]
    for r in d["plugins"][:40]:
        lines.append(f"- {r.get('name')} · {r.get('state', '?')}"
                     + (f" · {r.get('description','')[:50]}" if r.get("description") else ""))
    return "\n".join(lines)


def _cmd_wf(s, rest: str = "") -> str:
    from api.extensions import list_workflow_runs

    d = list_workflow_runs(3)
    if not d.get("runs"):
        return "⚠️ 还没有 JS 编排快照（跑一次 /orchestrate ad-hoc 后这里可见；面板「JS 编排」同源）"
    lines = ["**最近 JS 编排运行**（完整图 → 侧栏「JS 编排」面板）"]
    for r in d["runs"]:
        mark = "✓" if r.get("success") else "✗"
        lines.append(f"- {mark} {r.get('label') or 'unnamed'} · {r.get('agent_count', 0)} agents · "
                     f"{round(float(r.get('elapsed') or 0), 1)}s · {r.get('ts_iso','')}"
                     + (f" · {str(r.get('error'))[:60]}" if not r.get("success") else ""))
    return "\n".join(lines)


def _cmd_clear(s, rest: str = "") -> str:
    s["messages"] = []
    return "✅ 已清空当前 UI 会话消息历史（账本与快照不受影响）"


# ── 2026-10-26 批 C: 命令面板工具无头化（CUI 45 条 → Web 44 条新条目全对齐）──
# 分派层契约升级:
#   1) LLM 任务类命令 fn(s, rest) 返回 ("__engine__", task_text) 元组 →
#      _run_command 检测到元组后按会话 auto_approve 转发 light 引擎 / 真核
#      （_run_light / _run_react_core, 事件契约与正常聊天回合一致）;
#      无任务文本时返回用法提示（str, 不耗 LLM）。
#   2) 无头类命令 fn(s, rest) 直接返回 str（会话态/只读数据, 不占 LLM 回合）。
# core/cli 数据源全部在 handler 内 lazy import（模块顶层禁 import cli —
# 见 tests/regress/test_regress_ui_command_catalog.py 的 AST 锁）。

def _engine_command(name: str, example: str):
    """LLM 任务类命令的无头入口工厂。"""
    def fn(s, rest: str = ""):
        task = rest.strip().strip('"').strip("'").strip()
        if not task:
            return f"⚠️ /{name} 需要任务文本，例如：\n  /{name} {example}"
        return ("__engine__", task)
    fn.__name__ = f"_cmd_{name}_engine"
    return fn


# (name, desc, example) — 任务文本原样转发引擎, 描述即 LLM 语境
_ENGINE_TASKS = [
    ("run", "执行一次性任务 (LLM)", "把这个项目 README 总结成 3 条要点"),
    ("task", "用子代理执行任务 (LLM)", "列出项目里最大的 5 个文件"),
    ("smart", "智能多 Agent 协作 (LLM)", "为登录模块设计一套测试方案"),
    ("explore", "用 explore 子代理探索 (LLM)", "解释 cli/ 目录的整体结构"),
    ("build", "用 build 子代理构建 (LLM)", "检查前端能否成功构建"),
    ("analyze", "数据分析 (LLM)", "分析这个会话消息量偏大的原因"),
    ("review", "代码审查 (LLM)", "审查 cli/command_panel.py 的代码风格"),
    ("scrape", "数据爬取 (LLM)", "获取百度热搜 top10"),
    ("automate", "GUI 自动化 (LLM)", "打开 Safari 并访问百度"),
    ("chat", "聊天模式 (LLM)", "继续讨论模型选型话题"),
    ("workflows", "编排入口 (LLM)", "列出当前可用的编排 Pattern"),
]


# 2026-10-27 批 D: 多 Agent JS 编排无头化（/orchestrate /agents, 真编排管线）
# 分派 fn 返回 ("__orchestrate__", task, forced_pattern) →
# _run_command 检测到元组后走真 JS 编排管线（ChatHandler._llm_write_workflow LLM 写 JS 脚本
# → run_claude_workflow Node 多 Agent DAG; 语义与 CLI /orchestrate 一致, 快照落盘 JS 编排面板可见）;
# 与 __engine__（单 Agent ReAct 工具环）明确区分。1 或 3 Pattern 编号前缀与 CLI
# handle_orchestrate docstring 对齐。cli/core 全部 lazy import（AST 锁: 顶层禁 cli）。
_ORCH_TASKS = [
    ("orchestrate", "多 Agent JS 编排 (LLM)", "搜索 → 阅读 → 总结 百度AI新闻"),
    ("agents", "多 Agent 协作 (LLM)", "让两个角色辩论这个设计方案"),
]


def _orchestrate_command(name: str, example: str):
    """多 Agent JS 编排命令无头入口工厂（无任务 → 用法提示; 有任务 → 编排标记元组）。"""
    import re as _re

    def fn(s, rest: str = ""):
        task = rest.strip()
        if not task:
            return (f"⚠️ /{name} 需要任务文本，例如：\n  /{name} {example}\n"
                    f"  可带 Pattern 编号前缀（1 或 3）: /{name} 1 {example}")
        m = _re.match(r"^(\d+)\s*", task)
        forced = ""
        if m and m.group(1) in ("1", "3"):
            forced = m.group(1)
            task = task[m.end(1):].strip() or task
        return ("__orchestrate__", task, forced)
    fn.__name__ = f"_cmd_{name}_orchestrate"
    return fn


def _cmd_cmds(s, rest: str = "") -> str:
    res = ui_commands_catalog()
    lines = ["📋 命令目录（全量）— Web 弹菜单是其可视化版, 这里按组列出:", ""]
    for g in res["groups"]:
        lines.append(g["title"])
        for c in g["commands"]:
            mark = "✅" if c.get("executable") else "❌"
            lines.append(f"  {mark} /{c['name']} — {c['desc'][:44]}")
        lines.append("")
    return "\n".join(lines)


def _cmd_history(s, rest: str = "") -> str:
    msgs = [m for m in (s.get("messages") or []) if str(m.get("content") or "").strip()][-12:]
    if not msgs:
        return "📜 当前会话还没有历史（/clear 清空, /undo 回退）"
    lines = ["📜 最近历史（至多 12 条）:"]
    for m in msgs:
        who = "👤 用户" if m.get("role") == "user" else "🤖 助手"
        lines.append(f"- {who} {str(m.get('content')).strip()[:80]}")
    return "\n".join(lines)


def _cmd_debug(s, rest: str = "") -> str:
    s["debug_mode"] = not s.get("debug_mode", False)
    return f"🐞 debug_mode = {'ON' if s['debug_mode'] else 'OFF'}（本 Web 会话级开关）"


def _cmd_think(s, rest: str = "") -> str:
    s["think_mode"] = not s.get("think_mode", False)
    return f"💭 think_mode = {'ON' if s['think_mode'] else 'OFF'}（本 Web 会话级开关）"


def _cmd_mode(s, rest: str = "") -> str:
    sub = rest.strip()
    if not sub:
        return f"⚙️ 当前 mode = {s.get('mode') or 'default'}（可设: /mode chat /mode think /mode debug）"
    s["mode"] = sub
    return f"⚙️ mode 已设为 {sub}"


def _cmd_agent(s, rest: str = "") -> str:
    sub = rest.strip()
    if sub.lower().startswith("call ") and sub[5:].strip():
        return ("__engine__", f"选择合适的子代理完成以下任务: {sub[5:].strip()}")
    if sub.lower() in ("", "list"):
        return ("🤖 子代理管理\n- /agent call <任务> → 转发引擎（智能选代理, 不占 REPL）\n"
                "- /agent list → 代理注册表在 CLI 侧, Web 无头暂不可用（终端跑 /agent list）")
    return f"⚠️ 未知子代理动作 /agent {sub}（可用: call <任务> / list）"


def _cmd_game(s, rest: str = "") -> str:
    import random
    sub = rest.strip().split(None, 1)
    kind = sub[0].lower() if sub and sub[0] else ""
    arg = sub[1] if len(sub) > 1 else ""
    if kind == "dice":
        n = 1
        if arg:
            try:
                n = max(1, min(int(arg), 10))
            except ValueError:
                return "⚠️ /game dice [数量]，数量取 1-10 的整数"
        vals = [random.randint(1, 6) for _ in range(n)]
        extra = "🎊 有 6 点！" if 6 in vals else ("😔 全是 1 点……" if all(v == 1 for v in vals) else "")
        return f"🎲 掷骰子{'×' + str(n) if n > 1 else ''}: {vals} 合计 {sum(vals)}{extra}"
    if kind == "rps":
        picks = {"石头": "石头", "剪刀": "剪刀", "布": "布"}
        if arg not in picks:
            return "⚠️ /game rps <石头|剪刀|布>，例如 /game rps 石头（Web 无头版需带出手, CUI 版交互输入）"
        mine = random.choice(list(picks))
        if mine == arg:
            return f"✊ 石头剪刀布: 你出{arg} vs 我出{mine} → 🤝 平局"
        user_wins = (arg == "石头" and mine == "剪刀") or (arg == "剪刀" and mine == "布") or (arg == "布" and mine == "石头")
        return f"✊ 石头剪刀布: 你出{arg} vs 我出{mine} → {'🎉 你赢了' if user_wins else '😢 你输了'}"
    if kind == "guess":
        if arg in ("start", "new", ""):
            s["guess"] = {"number": random.randint(1, 100), "attempts": 0}
            return "🎯 猜数字开始: 我想了个 1-100 的数字, 发 /game guess <数字>（/game guess end 结束）"
        if arg == "end":
            g = s.pop("guess", None)
            return f"🏁 已结束（答案 {g['number']}, 猜了 {g['attempts']} 次）" if g else "🏁 没有进行中的猜数字（/game guess start 开局）"
        try:
            n = int(arg)
        except ValueError:
            return "⚠️ /game guess <数字>（或 start / end）"
        g = s.get("guess")
        if not g:
            g = {"number": random.randint(1, 100), "attempts": 0}
            s["guess"] = g
            n += 1
        g["attempts"] += 1
        if n == g["number"]:
            s.pop("guess", None)
            return f"🎉 猜对了！数字是 {g['number']}, 共 {g['attempts']} 次"
        return f"{'📈 太小了' if n < g['number'] else '📉 太大了'}（第 {g['attempts']} 次, /game guess end 放弃）"
    return ("🎮 小游戏（Web 无头版）\n- /game dice [数量] → 掷骰子\n"
            "- /game rps <石头|剪刀|布> → 石头剪刀布\n"
            "- /game guess start / <数字> / end → 猜数字")


def _cmd_fun(s, rest: str = "") -> str:
    import random

    from cli.fun_tools import (  # 数据单源在 CLI（无头批 C 数据/呈现分离）
        FACTS,
        FORTUNES,
        JOKES,
    )
    sub = rest.strip().lower()
    if sub.startswith("joke"):
        return "😄 " + random.choice(JOKES)
    if sub.startswith("fact"):
        return "🧠 " + random.choice(FACTS)
    if sub.startswith("fortune"):
        return "🔮 " + random.choice(FORTUNES)
    return "🎪 趣味工具\n- /fun joke → 随机笑话\n- /fun fact → 冷知识\n- /fun fortune → 今日运势"


def _cmd_art(s, rest: str = "") -> str:
    from cli.ascii_art import ART  # 数据单源在 CLI（无头批 C 数据/呈现分离）
    key = rest.strip().lower() or "cat"
    if key not in ART:
        return f"⚠️ 没有 /art {key}, 可用: {' '.join(ART)}"
    return f"🎨 /art {key}\n```\n{ART[key]}```"


def _cmd_sessions(s, rest: str = "") -> str:
    kw = rest.strip().lower()

    def _hay(r):
        head = (r.get("title") or "") + " " + " ".join(str(m.get("content")) for m in (r.get("messages") or [])[-40:])
        return head.lower()

    rows = sorted(_sessions.items(), key=lambda kv: kv[1].get("updated") or kv[1].get("created") or 0, reverse=True)
    rows = [(sid, r) for sid, r in rows if not kw or kw in _hay(r)]
    if not rows:
        return f"📭 没有{('匹配 ' + repr(kw)) if kw else ''}的历史会话"
    lines = [f"🗂 共 {len(rows)} 个会话（显示前 10, 切换请用左侧栏）:"]
    for sid, r in rows[:10]:
        title = r.get("title") or (str((r.get("messages") or [{}])[0].get("content", ""))[:24] if r.get("messages") else "(空会话)")
        lines.append(f"- `{sid}` · {title} · {len(r.get('messages') or [])} 条 · {time.strftime('%m-%d %H:%M', time.localtime(r.get('updated') or r.get('created') or 0))}")
    return "\n".join(lines)


def _cmd_switch(s, rest: str = "") -> str:
    kw = rest.strip().lower()
    if not kw:
        return "⚠️ /switch <关键词> 定位历史会话；实际切回请点左侧栏（Web 无头不自动切会话）"
    for sid, r in _sessions.items():
        hay = ((r.get("title") or "") + " " + " ".join(str(m.get("content")) for m in (r.get("messages") or [])[-40:])).lower()
        if kw in hay:
            return f"🔀 目标会话 `{sid}`: {(r.get('title') or '(未命名)')} · {len(r.get('messages') or [])} 条消息 — 在左侧栏点它即可切回"
    return f"🔍 没找到匹配 {kw!r} 的会话（可先 /sessions {rest.strip()} 看全列表）"


def _cmd_memory(s, rest: str = "") -> str:
    msgs = s.get("messages") or []
    n_user = sum(1 for m in msgs if m.get("role") == "user")
    n_asst = sum(1 for m in msgs if m.get("role") == "assistant")
    lines = [f"🧠 当前会话记忆: {len(msgs)} 条（用户 {n_user} / 助手 {n_asst}）"]
    try:
        from core.memory.conversation_ledger import stats as _ledger_stats
        led = _ledger_stats(_ui_user_id())
        if led:
            if isinstance(led, dict):
                lines.append("📒 用户账本: " + " · ".join(f"{k}={v}" for k, v in led.items()))
            else:
                lines.append(f"📒 用户账本: {led}")
    except Exception:  # noqa: BLE001
        lines.append("📒 用户账本: （ledger 数据源暂不可用）")
    lines.append("说明: 跨会话语义检索 /recall, 账本检索 /ledger")
    return "\n".join(lines)


def _cmd_limits(s, rest: str = "") -> str:
    try:
        # 2026-11-24: 不再读 react_core._MAX_ROUNDS(=10)——那是 CLI 快捷入口的回退值,
        # 不是 web/API 实际额度。按本会话真实双引擎显示，命令面板不再给错数。
        from web_app.engine import DEFAULT_MAX_ROUNDS as _LIGHT_ROUNDS
        cap = f"真核 {REACT_CORE_MAX_ROUNDS} 轮 / 轻引擎 {_LIGHT_ROUNDS} 轮"
    except Exception:  # noqa: BLE001
        cap = "（引擎常量未加载, 走引擎默认）"
    eng = "真核 run_unified（auto_approve）" if s.get("auto_approve") else "轻引擎 + 审批门（严格模式）"
    return (f"🚦 ReAct 上限: {cap}\n⚙️ 本会话引擎 = {eng}\n"
            f"📏 当前消息 {len(s.get('messages') or [])} 条（引擎按自身阈值自动压缩上下文）")


def _cmd_ledger(s, rest: str = "") -> str:
    from core.memory.conversation_ledger import recent, search
    uid = _ui_user_id()
    sub = rest.strip()
    if not sub:
        entries = recent(uid, 8)
        if not entries:
            return "📒 暂无对话流水账本条目（本次会话跑完后落账本, 届时可见）"
        lines = [f"📒 最近 {len(entries)} 条账本:"]
        for e in entries:
            lines.append("- " + (str(e)[:100] if not isinstance(e, dict) else " · ".join(f"{k}={str(v)[:40]}" for k, v in list(e.items())[:4])))
        return "\n".join(lines)
    hits = search(sub, uid, 8) or []
    if not hits:
        return f"📒 账本里没有匹配 {sub!r} 的对话"
    lines = [f"📒 账本检索 {sub!r}（{len(hits)} 条）:"]
    for e in hits:
        lines.append("- " + (str(e)[:100] if not isinstance(e, dict) else " · ".join(f"{k}={str(v)[:40]}" for k, v in list(e.items())[:4])))
    return "\n".join(lines)


def _cmd_continue(s, rest: str = "") -> str:
    msgs = [m for m in (s.get("messages") or []) if str(m.get("content") or "").strip() and m.get("role") in ("user", "assistant")]
    if not msgs:
        return "📎 没有可续接的任务: 本会话还是空的"
    last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    last_asst = next((m for m in reversed(msgs) if m.get("role") == "assistant"), None)
    lines = ["📎 上次未完成任务的续接上下文:"]
    if last_user:
        lines.append(f"- 最后请求: {str(last_user.get('content'))[:120]}")
    if last_asst:
        lines.append(f"- 最后进展: {str(last_asst.get('content'))[:120]}")
    lines.append("续接: 发 /run <下一步指令>（LLM 任务, 引擎带本会话历史执行）")
    return "\n".join(lines)


def _cmd_recall(s, rest: str = "") -> str:
    kw = rest.strip()
    if not kw:
        return "⚠️ /recall <关键词> 检索老会话（语义优先, 无向量索引时 fallback 账本）"
    hits = None
    src = "会话向量索引"
    try:
        from core.memory.session_vector_index import get_session_index
        idx = get_session_index()
        if hasattr(idx, "search"):
            hits = idx.search(kw, top_k=5)
    except Exception:  # noqa: BLE001
        hits, src = None, "会话向量索引（不可用 → 账本 fallback）"
    if not hits:
        try:
            from core.memory.conversation_ledger import search as _led_search
            hits = _led_search(kw, _ui_user_id(), 5)
            src = "对话流水账本（关键词 fallback）"
        except Exception:  # noqa: BLE001
            hits = []
    if not hits:
        return f"🔍 没检索到与 {kw!r} 相关的老会话"
    lines = [f"🔍 {kw!r}（{src}, top {min(5, len(hits))}）:"]
    for h in hits[:5]:
        if isinstance(h, dict):
            lines.append(f"- [{h.get('session_id') or '?'}] {str(h.get('content') or h)[:80]}")
        else:
            lines.append(f"- {str(h)[:80]}")
    return "\n".join(lines)


def _cmd_profile(s, rest: str = "") -> str:
    from core.memory.user_profile import get_user_profile
    up = get_user_profile(_ui_user_id())
    data = getattr(up, "_data", None)
    facts = (data or {}).get("facts") if isinstance(data, dict) else getattr(up, "facts", [])
    prefs = (data or {}).get("preferences") if isinstance(data, dict) else getattr(up, "preferences", [])
    facts = facts or []
    prefs = prefs or []
    if not facts and not prefs:
        return "👤 还没有用户画像数据（facts/preferences 为空）"
    lines = [f"👤 用户画像 ({_ui_user_id()}): {len(facts)} 条 facts · {len(prefs)} 条 preferences"]
    for f in facts[-3:]:
        lines.append(f"- fact: {str(f)[:90]}")
    for p in prefs[-3:]:
        lines.append(f"- pref: {str(p)[:90]}")
    return "\n".join(lines)


def _cmd_undo(s, rest: str = "") -> str:
    n = 1
    arg = rest.strip()
    if arg:
        try:
            n = max(1, int(arg))
        except ValueError:
            return "⚠️ /undo <轮数> 需要整数轮数"
    msgs = s.get("messages") or []
    cut = min(len(msgs), n * 2)
    s["messages"] = msgs[:cut]
    return f"↩️ 已回退 {cut // 2} 轮（移除 {len(msgs) - cut} 条消息）" if cut else "↩️ 没有可回退的消息"


def _cmd_reset(s, rest: str = "") -> str:
    if rest.strip().lower() == "all":
        s["messages"] = []
        for k in ("guess", "debug_mode", "think_mode", "mode", "title"):
            s.pop(k, None)
        return "♻️ /reset all: 已清空会话历史、临时状态（猜数字/调试/模式）与标题（账本不受影响）"
    s["messages"] = []
    return "♻️ 已清空当前会话历史（/reset all 连临时状态一起清）"


def _cmd_title(s, rest: str = "") -> str:
    t = rest.strip()
    if not t:
        cur = s.get("title") or "(未命名)"
        return f"🏷 当前标题: {cur}\n设置: /title <标题>"
    s["title"] = t
    return f"🏷 会话标题已设为: {t}（左侧栏同步显示）"


def _cmd_quit(s, rest: str = "") -> str:
    return "🚪 Web 端没有终端可退出 —— 等价操作: /clear 清空重开, 或左侧栏「新会话」"


def _cmd_save(s, rest: str = "") -> str:
    return ("⚠️ /save（导出会话到 ~/Desktop）是 CLI 侧文件写操作, Web 无头暂不开启\n"
            "终端里跑: python cli.py /save 或 /save <目录>")


def _cmd_compress(s, rest: str = "") -> str:
    msgs = s.get("messages") or []
    if len(msgs) <= 6:
        return "ℹ️ 上下文还不到需要压缩的量（≤6 条）; 引擎到阈值会自动压缩"
    keep = msgs[-4:]
    s["messages"] = [{"role": "assistant", "content": f"[上下文已压缩: 收拢了 {len(msgs) - len(keep)} 条早期消息]", "ts": time.time()}] + keep
    return f"🗜 已手动压缩: {len(msgs)} → {len(s['messages'])} 条消息"


def _cmd_skill(s, rest: str = "") -> str:
    return "🧩 Skill 机制（SKILL.md 发现/注册）在 CLI 侧执行, Web 无头暂不开启 /skill\n终端里跑: /skill list"


def _cmd_show(s, rest: str = "") -> str:
    return "⚠️ /show <id> 展开折叠输出是 REPL 控制台特性, Web 无折叠机制, 暂不开启"


def _cmd_config(s, rest: str = "") -> str:
    sub = rest.strip().lower()
    if sub.startswith("set ") or sub.startswith("get "):
        return "⚠️ /config set/get 会改全局配置文件（副作用）, Web 无头暂不开启\n终端里跑: /config show"
    from api.extensions import llm_runtime_summary
    d = llm_runtime_summary()
    lines = ["⚙️ 当前 LLM 配置（只读）:"]
    for p in d.get("providers", []):
        mark = "✅" if p.get("available") else "❌"
        lines.append(f"- {mark} {p.get('name') or p.get('id')}: {p.get('model')}")
    lines.append(f"默认路由: {d.get('default') or 'default'}")
    return "\n".join(lines)


UI_COMMANDS = [
    {"name": "help", "desc": "查看 UI 快捷命令列表", "fn": _cmd_help, "example": "", "engine": False},
    {"name": "status", "desc": "会话 / LLM 统计（24h）", "fn": _cmd_status, "example": "", "engine": False},
    {"name": "tools", "desc": "工具全表（内置/MCP/插件）", "fn": _cmd_tools, "example": "", "engine": False},
    {"name": "mcp", "desc": "已配置 MCP server", "fn": _cmd_mcp, "example": "mcp list", "engine": False},
    {"name": "model", "desc": "LLM provider 与可用性", "fn": _cmd_model, "example": "", "engine": False},
    {"name": "plugin", "desc": "已发现插件", "fn": _cmd_plugin, "example": "plugin list", "engine": False},
    {"name": "wf", "desc": "最近 3 次 JS 编排快照", "fn": _cmd_wf, "example": "", "engine": False},
    {"name": "clear", "desc": "清空当前会话消息历史", "fn": _cmd_clear, "example": "", "engine": False},
    # 2026-10-26 批 C: LLM 任务类（带任务文本时转发引擎, 不带时回用法提示）
] + [
    {"name": n, "desc": d, "fn": _engine_command(n, ex), "example": ex, "engine": True}
    for (n, d, ex) in _ENGINE_TASKS
] + [
    # 2026-10-27 批 D: 多 Agent JS 编排 — 返回 __orchestrate__ 标记, 走真编排管线（非 ReAct）
    {"name": n, "desc": d, "fn": _orchestrate_command(n, ex), "example": ex, "engine": True}
    for (n, d, ex) in _ORCH_TASKS
] + [
    {"name": "cmds", "desc": "命令目录全表（弹菜单的无头版）", "fn": _cmd_cmds, "example": "", "engine": False},
    {"name": "history", "desc": "查看会话历史记录", "fn": _cmd_history, "example": "", "engine": False},
    {"name": "debug", "desc": "切换调试模式", "fn": _cmd_debug, "example": "", "engine": False},
    {"name": "think", "desc": "切换思考模式显示", "fn": _cmd_think, "example": "", "engine": False},
    {"name": "mode", "desc": "会话模式切换", "fn": _cmd_mode, "example": "chat", "engine": False},
    {"name": "agent", "desc": "子代理调用/管理", "fn": _cmd_agent, "example": "agent call 审查这段代码", "engine": False},
    {"name": "game", "desc": "小游戏（无头版）", "fn": _cmd_game, "example": "game dice", "engine": False},
    {"name": "fun", "desc": "趣味工具（笑话/冷知识/运势）", "fn": _cmd_fun, "example": "fun joke", "engine": False},
    {"name": "art", "desc": "ASCII 艺术", "fn": _cmd_art, "example": "art cat", "engine": False},
    {"name": "sessions", "desc": "历史会话列表", "fn": _cmd_sessions, "example": "sessions 测试", "engine": False},
    {"name": "switch", "desc": "按关键词定位历史会话", "fn": _cmd_switch, "example": "switch 代码审查", "engine": False},
    {"name": "memory", "desc": "当前会话记忆 / 账本统计", "fn": _cmd_memory, "example": "", "engine": False},
    {"name": "limits", "desc": "ReAct 轮次/步数上限", "fn": _cmd_limits, "example": "", "engine": False},
    {"name": "ledger", "desc": "检索对话流水账本", "fn": _cmd_ledger, "example": "ledger 昨天", "engine": False},
    {"name": "continue", "desc": "跨会话续接上下文", "fn": _cmd_continue, "example": "", "engine": False},
    {"name": "recall", "desc": "老会话语义检索", "fn": _cmd_recall, "example": "recall 百度热搜", "engine": False},
    {"name": "profile", "desc": "用户画像 (facts/preferences)", "fn": _cmd_profile, "example": "", "engine": False},
    {"name": "undo", "desc": "回退 N 轮会话历史", "fn": _cmd_undo, "example": "undo 2", "engine": False},
    {"name": "reset", "desc": "重置会话历史", "fn": _cmd_reset, "example": "reset all", "engine": False},
    {"name": "title", "desc": "为当前会话设置标题", "fn": _cmd_title, "example": "title 代码审查", "engine": False},
    {"name": "quit", "desc": "退出（Web 端给等价操作提示）", "fn": _cmd_quit, "example": "", "engine": False},
    {"name": "save", "desc": "导出会话（CLI 侧能力, Web 提示）", "fn": _cmd_save, "example": "", "engine": False},
    {"name": "compress", "desc": "手动压缩上下文", "fn": _cmd_compress, "example": "", "engine": False},
    {"name": "skill", "desc": "Skill 机制（CLI 侧能力, Web 提示）", "fn": _cmd_skill, "example": "", "engine": False},
    {"name": "show", "desc": "展开折叠输出（REPL 特性, Web 提示）", "fn": _cmd_show, "example": "", "engine": False},
    {"name": "config", "desc": "LLM 配置（只读; set/get 走 CLI）", "fn": _cmd_config, "example": "config show", "engine": False},
]


def _parse_slash(message: str):
    """'/tools' → ('tools',''); '/mcp github' → ('mcp','github'); 普通消息 → None。"""
    m = (message or "").lstrip()
    if not m.startswith("/"):
        return None
    parts = m[1:].split(None, 1)
    if not parts or not parts[0]:
        return None
    return parts[0].lower(), (parts[1] if len(parts) > 1 else "")


# 2026-10-27 批 D: 已知 UI 命令名集合 — /cmd 消息即使命未带 slash 标记也自动分派
# （前端 composer 直接输入 /orchestrate 回车时不会带 slash 字段, 必须服务端自识别,
# 否则整个 slash 命令体系对"手打"路径失效 → 用户实测 /orchestrate 走成 ReAct 的根因）
_UI_COMMAND_NAMES = {c["name"] for c in UI_COMMANDS}


async def _run_command(sid: str, s: Dict[str, Any], message: str, q: asyncio.Queue):
    """headless 快捷命令分派（不进 LLM 引擎; 结果 token + done 走同一事件契约）。"""
    parsed = _parse_slash(message)
    name = parsed[0] if parsed else ""
    rest = parsed[1] if parsed else ""
    entry = next((c for c in UI_COMMANDS if c["name"] == name), None)
    ok = entry is not None
    # 引擎转发路径（2026-10-26 批 C）: LLM 任务类命令（/run /task /agent call …）
    # 带任务文本时返回 ("__engine__", task) → 追加用户消息并转发 light 引擎 / 真核
    # （按会话 auto_approve, 事件契约与正常聊天回合一致）; 引擎自行 emit done,
    # 外层 _run_agent 的 finally 负责 stream_end。
    if entry:
        try:
            out = entry["fn"](s, rest)
        except Exception as e:  # noqa: BLE001
            out = f"⚠️ /{name} 执行失败: {type(e).__name__}: {str(e)[:120]}"
        if isinstance(out, tuple) and out and out[0] == "__orchestrate__":
            # 2026-10-27 批 D: 多 Agent JS 编排 — 走真编排管线（Node 多 Agent DAG）, 非单 Agent ReAct
            # chat 端点已追加过用户消息, 此处不再重复追加（避免会话历史里出现双份 /orchestrate）
            task_text = out[1]
            forced_pattern = out[2] if len(out) > 2 else ""
            s["status"] = "running"
            s["updated"] = time.time()
            _persist_sessions()
            await _run_orchestrate_task(sid, s, task_text, forced_pattern, q)
            return

        if isinstance(out, tuple) and out and out[0] == "__engine__":
            task_text = out[1]
            # chat 端点已追加过用户消息, 此处不再重复追加
            s["status"] = "running"
            s["updated"] = time.time()
            _persist_sessions()
            model = (s.get("model") or "").strip()
            if model == "default":
                model = ""
            # 2026-12-10 第 4 部分 P0：与 _run_agent 同源 — bot 档案块注入引擎任务文本
            _block, _pol = _bot_assembly(s)
            if not model and _pol and _pol.get("model"):
                model = _pol["model"]
            if _block:
                task_text = task_text + "\n\n" + _block
            if s.get("auto_approve"):
                await _run_react_core(sid, s, model, task_text, q)
            else:
                await _run_light(sid, s, model, task_text, q)
            return
    else:
        out = None
    if entry is None:
        out = (f"⚠️ 没有这个 UI 快捷命令 /{name or '(空)'} —— \n\n" + _cmd_help(s))
    await q.put({"type": "token", "text": out})
    s["messages"].append({"role": "assistant", "content": out, "ts": time.time()})
    s["updated"] = time.time()
    _persist_sessions()
    await q.put({"type": "done", "answer": out, "success": ok})


@router.get("/extensions/ui-commands")
def list_ui_commands():
    """UI 快捷命令菜单（前端 `/` 弹菜单数据源; 单源 = UI_COMMANDS）。

    注意: 不能放 /sessions/commands —— 会被 /sessions/{sid} 路由吞掉
    （"commands" 当 sid, 实测返回 会话不存在）; 与 plugins/tools/providers
    同级走 /extensions 段。
    """
    return {"commands": [{"name": c["name"], "desc": c["desc"], "example": c.get("example", ""), "engine": c.get("engine", False)} for c in UI_COMMANDS]}


@router.get("/extensions/ui-commands-catalog")
def ui_commands_catalog():
    """全量命令目录（2026-10-26 批 B: 前端 ⌘K 全面命令面板数据源; 单源 = CLI, 自动跟 CLI 同步）。

    懒导入 cli.command_panel / cli.command_parser（模块顶层 import 会拖 termios/tty/rich,
    故只在端点内导入, 不进服务启动路径）; 每命令标 executable（= 现有 UI_COMMANDS 的
    name, headless 可执行）, 前端据此区分「壳内可执行」vs「REPL-only → 复制命令到 CLI 端」。
    UI-only 命令（/wf 等: headless 可执行但 CLI 无对应）并入目录, 避免面板丢项。
    cli 缺失时 try/except 兜底 → 空 groups + note, 不 500。
    """
    try:
        from cli.command_panel import get_category_groups
        from cli.command_parser import CommandParser

        groups = get_category_groups()
        help_map = CommandParser.COMMAND_HELP
    except Exception as e:  # noqa: BLE001
        return {"groups": [], "note": f"CLI 命令目录暂不可用: {type(e).__name__}: {str(e)[:80]}"}

    executable = {c["name"] for c in UI_COMMANDS}
    examples = {c["name"]: c.get("example", "") for c in UI_COMMANDS}
    engine_flags = {c["name"]: c.get("engine", False) for c in UI_COMMANDS}
    out: list = []
    for gtitle, cmds in groups:
        rows = [
            {
                "name": c.lstrip("/"),
                "desc": help_map.get(c, "") or "",
                "executable": c.lstrip("/") in executable,
                "example": examples.get(c.lstrip("/"), ""),
                # 2026-10-26 批 C: ⚡ LLM 任务标（前端据此走 onPrefill 预填, 不发射空参）
                "engine": engine_flags.get(c.lstrip("/"), False),
            }
            for c in cmds
        ]
        out.append({"title": gtitle, "commands": rows})

    seen = {r["name"] for g in out for r in g["commands"]}
    ui_only = [c for c in UI_COMMANDS if c["name"] not in seen]
    if ui_only:
        out.append({
            "title": "🖥 UI",
            "commands": [{
                "name": c["name"],
                "desc": c["desc"],
                "executable": True,
                "example": c.get("example", ""),
                "engine": c.get("engine", False),
            } for c in ui_only],
        })
    return {"groups": out, "note": ""}


def _bot_assembly(s: Dict[str, Any]) -> tuple:
    """2026-12-10 第 4 部分 P0：按会话归属 bot 装配档案（api.routes.bots 档案家）。

    返回 (profile_block, execution_policy)：
      profile_block = soul + MEMORY.md + 执行环境（云电脑）注入块（用户消息级追加,
        不碰 react_core 系统提示 / base.txt 硬规则 —— 提示词质量 P0-P5 线红线）；
      execution_policy = P1/P2 策略面 {model, permission, mcpServers}（api.routes.bots
        .bot_execution_policy 单一来源）—— model 缺省继承源；mcpServers 喂
        _bot_mcp_disallowed（P2 per-bot MCP 过滤）。归档/无 bot/故障 → ("", None)，
        行为零变化（不炸回合）。
    """
    bot_id = str(s.get("bot") or "").strip()
    if not bot_id:
        return "", None
    try:
        from api.routes.bots import bot_execution_policy, compose_bot_profile_block
        block = compose_bot_profile_block(bot_id)
        return block, bot_execution_policy(bot_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"bot 档案装配失败 (bot={bot_id}): {type(e).__name__}: {str(e)[:80]}")
        return "", None


def _bot_mcp_disallowed(policy: Optional[Dict[str, Any]]) -> Optional[List[str]]:
    """P2 per-bot MCP 过滤（2026-12-10）：档案 mcpServers → 真核 run_unified 的
    disallowed_tools（既有参数, 零改 tool_registry/react_core 并行线）:
      policy None / mcpServers None = 不过滤（全部, 旧行为）；
      [] = 显式清空 → 禁全部 MCP 工具；
      [..] = 只放行名单内 server → 禁名单外 server 的 MCP 工具名。
    读当前注册表快照（每回合重算, 懒展开的 server 下回合自愈）；stub 不计。
    """
    if not policy or policy.get("mcpServers") is None:
        return None
    allowed = set(policy.get("mcpServers") or [])
    try:
        from core.multi_agent_v2.tools.tool_registry import get_tool_registry
        tools = getattr(get_tool_registry(), "_tools", {}) or {}
    except Exception:  # noqa: BLE001
        return None
    out: List[str] = []
    for td in tools.values():
        if "stub" in (getattr(td, "tags", None) or []):
            continue
        srv = getattr(td, "server", "") or ""
        if srv and srv not in allowed:
            out.append(getattr(td, "name", ""))
    return [n for n in out if n]


def _agent_task_done(sid: str, t: asyncio.Task) -> None:
    """_run_agent task 的 done 回调：取走异常防 GC 告警，崩溃留痕。"""
    exc = t.exception() if not t.cancelled() else None
    if exc is not None:
        logger.error(f"session {sid} agent 任务崩溃", exc_info=exc)


class _AllowlistGate:
    """P1+ (2026-12-11): bot 档案 alwaysAllow 放行集 → 严格会话审批门自动放行。

    包一层 ApprovalGate（web_app/engine.py 引擎零改动, 鸭子接口 request/decide/_timeout）:
    命中放行集的工具调用 request 立即返回已解析 future(=allow), 引擎照常发
    approval_request/approval_decision(allow) 事件（UI 卡一闪自决, 事件契约不变）;
    未命中走内层真挂起（POST /approve → decide 真解析, 旧行为零变化）。

    条目语义（对齐 OMB「Always allow this command」保守口径, 不做前缀匹配——
    `git` 不得放过 `git push`）:
      - 条目 == 工具名（run_shell / write_file）→ 该工具全部调用放行;
      - 条目 == run_shell 的精确命令（args.command, 去两端空白后全等）→ 仅该命令放行。
    归档 bot / 无 bot → 放行集为空（bot_execution_policy None 同停, 归档即停注入口径）。
    """

    def __init__(self, inner: Any, allowlist: Optional[List[str]]):
        self._inner = inner
        self._allow = {str(e).strip() for e in (allowlist or []) if str(e).strip()}

    def request(self, tool_call_id: str, name: str, args: Dict[str, Any]) -> Any:
        cmd = str((args or {}).get("command") or "").strip()
        if name in self._allow or (cmd and cmd in self._allow):
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(True)
            logger.info(
                "alwaysAllow 放行: %s(%s) 命中 bot 放行集, 自动批准（严格会话）",
                name, (cmd[:60] + "…") if len(cmd) > 60 else (cmd or name),
            )
            return fut
        return self._inner.request(tool_call_id, name, args)

    def decide(self, tool_call_id: str, decision: str) -> bool:
        # 放行集命中项从不进内层 pending → 这里只会命中内层（未放行调用）, 原样转发
        return self._inner.decide(tool_call_id, decision)

    @property
    def _timeout(self) -> float:
        """引擎 L213 直读 approval._timeout（asyncio.wait_for 上界）, 原样透传。"""
        return self._inner._timeout

    @property
    def timeout(self) -> float:
        return self._inner.timeout


async def _run_bot_handoff_session(sid: str, s: Dict[str, Any], bot_ids: List[str],
                                   clean: str, q: asyncio.Queue) -> None:
    """live web 路径 @-mention → bot 档案定向私回（2026-12-12 补齐）。

    /api/sessions/{sid}/chat 此前漏了这段解析（只写进 legacy /api/chat）, 导致网端
    @B 不派给 B、整句落进主代理当普通任务。本函数复用 bots.run_bot_handoff 单一原语
    （8 态状态机 + per-bot 忙排队）, 结果按本会话 SSE 事件发回（token + done）, 与
    _run_light / _run_react_core 的事件契约一致。发起方=本会话 sid（parent）, 不切会话。
    """
    from api.routes.bots import run_bot_handoff

    parts: List[str] = []
    any_success = False
    for tid in bot_ids:
        try:
            _res = await run_bot_handoff(
                brief=clean, target_bot_id=tid, kind="work", reply="resume",
                initiator_sid=sid, user_id=_ui_user_id(),
            )
        except Exception as e:  # noqa: BLE001
            logger.error("run_bot_handoff(@%s) 失败: %s", tid, e, exc_info=True)
            parts.append(f"⚠️ @{tid} 派活失败：{e}")
            continue
        _bn = _res.get("bot_name") or tid
        if _res.get("success"):
            any_success = True
            _bout = _res.get("output") or "(无输出)"
            _qwait = float(_res.get("queued_wait_s") or 0)
            _lines = [f"### @{_bn}（bot 本人接活 · 会话 `{(_res.get('session_id') or '')[:12]}` · 已定向私回）"]
            # 2026-12-12 8 态状态机: B 忙时本条排过队 → wait chip（OMB「busy bots queue」）
            if _qwait > 0:
                _lines.append(f"⏳ {_bn} 正忙另一份活, 排队 {int(_qwait)} 秒后接上这份")
            _lines.append(_bout)
            parts.append("\n".join(_lines))
        else:
            _prov = _res.get("provenance") or ""
            _err = _res.get("error") or ""
            parts.append(f"### @{_bn}（bot 交接未成功 {_prov}）\n{_err or '(无输出)'}")
    icon = "✅" if any_success else "⚠️"
    reply_text = f"{icon} @-mention bot 已处理：\n\n" + "\n\n".join(parts)
    s["messages"].append({"role": "assistant", "content": reply_text, "ts": time.time()})
    s["updated"] = time.time()
    _persist_sessions()
    await q.put({"type": "token", "text": reply_text})
    await q.put({"type": "done", "answer": reply_text, "success": any_success})


async def _run_agent(sid: str, message: str, q: asyncio.Queue, slash: bool = False):
    """双引擎分流 + 统一异常落账（stop 取消 / 超时 / 崩溃）。slash=True 且消息为
    /cmd 形式时走 headless 快捷命令分派（不进 LLM 引擎, 2026-10-25）。"""
    s = _sessions[sid]
    # 模型透传：UI 落库占位 "default" / 空串 = provider 默认路由（model=""）
    model = (s.get("model") or "").strip()
    if model == "default":
        model = ""
    # 2026-12-10 第 4 部分 P0：bot 档案装配（soul + MEMORY.md + 云电脑块注入本回合引擎文本;
    # 会话 model 空 → 缺省继承档案 model）。slash 解析与历史落账仍用原文 message。
    _block, _pol = _bot_assembly(s)
    if not model and _pol and _pol.get("model"):
        model = _pol["model"]
    _engine_message = message + ("\n\n" + _block if _block else "")

    # 推送思考开始事件
    await q.put({"type": "token", "text": "⏳ 思考中..."})

    # 启动一个定期发送keepalive的任务，防止SSE超时
    async def keepalive():
        while True:
            await asyncio.sleep(20)
            try:
                await q.put({"type": "token", "text": "⏳ 继续处理中..."})
            except:  # noqa: BLE001
                break

    keepalive_task = asyncio.create_task(keepalive())

    try:
        # M1.6b 双引擎分流：
        #   auto_approve=True  信任模式 → 真核 run_unified（工具自带 shell_guard/permission 防护）
        #   auto_approve=False 严格模式 → 轻引擎 + ApprovalGate（危险工具挂起等 UI 审批卡）
        # UI 快捷命令（slash=True + /cmd 形式, 或 /cmd 命中已知命令表 → 自动识别）→ headless 分派, 不进引擎
        _parsed_cmd = _parse_slash(message)
        if _parsed_cmd and (slash or _parsed_cmd[0] in _UI_COMMAND_NAMES):
            await _run_command(sid, s, message, q)
        else:
            # 2026-12-12: @-mention → bot 档案定向私回（补齐 live 路径; 与 legacy /api/chat 同源,
            # parse_bot_mention 单一来源）。命中 bot → 走交接分支并 return（finally 收尾 status/stream_end）;
            # 未命中（@explore 内置 / @session / @all / 无 @）→ 回落双引擎, 零回归。
            from api.routes.bots import parse_bot_mention
            _bot_ids, _bot_clean = parse_bot_mention(message)
            if _bot_ids:
                await _run_bot_handoff_session(sid, s, _bot_ids, _bot_clean, q)
                return
            if not s.get("auto_approve"):
                await _run_light(sid, s, model, _engine_message, q)
            else:
                await _run_react_core(sid, s, model, _engine_message, q)
    except asyncio.CancelledError:
        # stop 端点取消在飞任务 — 落账后 re-raise 结束 task
        logger.info(f"session {sid} agent 执行被取消 (stop)")
        try:
            await q.put({"type": "token", "text": "⏹ 已按用户要求停止"})
            _sessions[sid]["messages"].append({"role": "assistant", "content": "⏹ 已按用户要求停止", "ts": time.time()})
            _sessions[sid]["updated"] = time.time()
            _persist_sessions()
            await q.put({"type": "error", "message": "cancelled"})
        except Exception:  # noqa: BLE001
            pass
        raise
    except asyncio.TimeoutError:
        logger.warning("Agent 执行超时")
        # 外层 300s 墙钟已取消（2026-11-24），这里只可能是内部 LLM/工具调用超时
        error_msg = "❌ 执行超时（内部调用超时）"
        await q.put({"type": "token", "text": error_msg})
        _sessions[sid]["messages"].append({"role": "assistant", "content": error_msg, "ts": time.time()})
        _sessions[sid]["updated"] = time.time()
        _persist_sessions()
        await q.put({"type": "error", "message": "执行超时"})
    except Exception as e:
        logger.error(f"Agent调用失败: {e}", exc_info=True)
        error_msg = f"❌ 错误: {type(e).__name__}: {str(e)[:200]}"
        await q.put({"type": "token", "text": error_msg})
        _sessions[sid]["messages"].append({"role": "assistant", "content": error_msg, "ts": time.time()})
        _sessions[sid]["updated"] = time.time()
        _persist_sessions()
        await q.put({"type": "error", "message": f"{type(e).__name__}: {e}"})

    finally:
        keepalive_task.cancel()
        _gates.pop(sid, None)
        _sessions[sid]["status"] = "idle"
        await q.put({"type": "stream_end"})


# ── M1.6b 双引擎实现 ──

async def _run_react_core(sid: str, s: Dict[str, Any], model: str, message: str, q: asyncio.Queue):
    """信任模式：真核 run_unified（修复(B) 跨回合记忆）。"""
    from core.multi_agent_v2.agents.unified_agent import run_unified

    # 2026-11-24 用户拍板：取消 300s 外层墙钟，不限时。
    # 原 wait_for(timeout=300) 是 10 轮时代装的保险丝；轮次抬到 50 后它会在
    # 约 12–15 轮处 cancel 掉 run_unified，丢掉全部中间成果（见 Hermes 执行记录
    # 2026-11-24-真核wait_for300秒墙钟截断分析.md）。现在按 50 轮额度自然结束。
    # 2026-12-10 P2 per-bot MCP 过滤: 档案 mcpServers → run_unified 既有 disallowed_tools
    # 参数（None = 不过滤, 旧行为零变化）; 归档/无 bot → None。
    _mcp_disallowed: Optional[List[str]] = None
    try:
        from api.routes.bots import bot_execution_policy
        _mcp_disallowed = _bot_mcp_disallowed(bot_execution_policy(str(s.get("bot") or "").strip()))
    except Exception:  # noqa: BLE001
        _mcp_disallowed = None

    result = await run_unified(
        message,
        max_rounds=REACT_CORE_MAX_ROUNDS,
        mode="react",
        user_id=_ui_user_id(),  # 2026-10-24 归口 CLI 口径（旧版按会话 id 散账本子目录, CLI 查不到 UI 对话）
        model=model,
        session_id=sid,  # 修复(B): 跨回合记忆——同会话复用 session，多轮不失忆
        session_bot=str(s.get("bot", "")),  # B1 2026-10-30: 归属 bot（JS 快照按工作区分目录）
        disallowed_tools=_mcp_disallowed,  # 2026-12-10 P2: per-bot MCP 过滤（None=全量）
    )

    # 提取回复内容。run_unified 实际透传 run_react 的返回：
    # {success, answer, iterations, tool_results, exit_reason, phase, diagnostic, error}
    # （旧实现解析 results/rounds/total_subtasks —— 键全不存在 → 页面只见
    #  "0 轮 0 子任务"，LLM 真实答案被吞，回归守卫 test_regress_session_adapter_answer.py）
    success = bool(result.get("success"))
    answer_text = (result.get("answer") or "").strip()
    rounds = result.get("iterations", 0)
    exit_reason = result.get("exit_reason", "")

    reply_parts = []
    if success:
        head = f"✅ 任务完成（共 {rounds} 轮"
        if exit_reason:
            head += f"，退出: {exit_reason}"
        reply_parts.append(head + "）")
        if answer_text:
            reply_parts.append(answer_text)
    else:
        # 2026-10-25: 失败分支也亮 exit_reason（如 verification_failed=验证门驳回、
        # idle_round_limit、llm_error）——旧版只读 error/diagnostic，验证门驳回这类
        # 无 error key 的失败用户只见「未知错误」占位（d2e355eb 09:03 replay 现场）
        fail_reason = result.get("error") or result.get("diagnostic") or ""
        if fail_reason:
            fail_reason = f"{fail_reason}（exit: {exit_reason}）" if exit_reason else fail_reason
        else:
            fail_reason = f"exit: {exit_reason}" if exit_reason else "未知错误"
        reply_parts.append(f"❌ 任务未完全完成: {fail_reason}")
        if answer_text:
            reply_parts.append(answer_text)

    answer = "\n\n".join(reply_parts)

    await q.put({"type": "token", "text": answer})
    s["messages"].append({"role": "assistant", "content": answer, "ts": time.time()})
    s["updated"] = time.time()
    _persist_sessions()
    await q.put({"type": "done", "answer": answer, "success": success})


async def _run_light(sid: str, s: Dict[str, Any], model: str, message: str, q: asyncio.Queue):
    """严格模式：轻引擎 ReAct + ApprovalGate（web_app/engine.py）。

    危险工具（write_file / run_shell）在 ApprovalGate 挂起并发协议 approval 事件
    （{id, tool, args_digest, risk_digest} = XlbSseEventFuture.approval 形状），
    UI 审批卡 → POST /approve → gate.decide 真解析 → 引擎继续（允许=执行 / 拒绝=回填
    [用户拒绝] 让模型换路）。跨回合记忆 = 会话 user/assistant 历史（tool 行不跨回合）。
    审批门超时（默认 120s）自动按拒绝处理，agent 不会永久挂死。
    """
    from web_app.engine import ApprovalGate
    from web_app.engine import run_agent as light_run_agent

    # P1+ (2026-12-11): bot 档案 alwaysAllow 放行集 → 命中项自动放行, 其余照挂卡
    # （归档/无 bot/档案家故障 → 空放行集, 旧行为零变化）
    try:
        from api.routes.bots import bot_execution_policy
        _pol = bot_execution_policy(str(s.get("bot") or "").strip())
        _allow = [str(e) for e in ((_pol or {}).get("alwaysAllow") or [])]
    except Exception:  # noqa: BLE001
        _allow = []
    gate = _AllowlistGate(ApprovalGate(timeout=120), _allow)
    _gates[sid] = gate

    # 跨回合历史：tool 行属于轻引擎内部上下文，不跨回合带（每回合重放 user/assistant）
    history = [dict(m) for m in s["messages"] if m.get("role") in ("user", "assistant")]
    rounds = 0
    success = False
    final_answer = ""
    pending_args: Dict[str, str] = {}  # tool_call id → args_digest（tool_result 拼完成步用）
    step_started: Dict[str, float] = {}  # tool_call id → 开始时刻 time.time()（2026-10-26 耗时增强: tool_result 处算 delta → duration_ms, 审批等待计入）
    try:
        async for ev in light_run_agent(
            history,
            max_rounds=0,  # 0 = 走引擎默认（50 轮，方案A同源），取消旧 8 轮硬上限
            model=model,
            approval=gate,
            auto_approve=False,
        ):
            t = ev.get("type")
            if t == "token":
                await q.put({"type": "token", "text": ev.get("text", "")})
            elif t == "round":
                rounds = ev.get("n", rounds)
            elif t == "tool_call":
                _cid = ev.get("id") or ""
                pending_args[_cid] = _compact_json(ev.get("args"))
                _started = time.time()  # 2026-10-26 起表: 前端在飞秒表的基准
                step_started[_cid] = _started
                await q.put({
                    "type": "tool",
                    "id": ev.get("id"),
                    "name": ev.get("name"),
                    "args_digest": pending_args.get(_cid),
                    "started_ts": _started,  # additive: 旧消费方无感
                })
            elif t == "approval_request":
                # 协议形状 = XlbSseEventFuture.approval（UI ApprovalCard 直接消费）
                await q.put({
                    "type": "approval",
                    "id": ev.get("id"),
                    "tool": ev.get("name"),
                    "args_digest": _compact_json(ev.get("args")),
                    "risk_digest": _risk_digest(ev.get("name"), ev.get("args")),
                })
            elif t == "approval_decision":
                d = ev.get("decision")
                note = "✅ 已批准执行" if d in ("allow", "auto") else "❌ 已拒绝（模型将换安全方式）"
                await q.put({"type": "token", "text": f"⏳ {ev.get('id')}: {note}"})
            elif t == "tool_result":
                _cid = ev.get("id") or ""
                _args_digest = pending_args.pop(_cid, "") or ""
                _start = step_started.pop(_cid, None)
                _now = time.time()
                # 2026-10-26 耗时增强: duration 含审批等待（产品取舍——"这步花了多久"含挂起期）
                _dur_ms = int((_now - _start) * 1000) if _start is not None else None
                await q.put({
                    "type": "tool",
                    "id": ev.get("id"),
                    "name": ev.get("name"),
                    "output_digest": str(ev.get("output"))[:300],
                    "started_ts": _start,
                    "duration_ms": _dur_ms,
                })
                # 完成步落会话步库（live SSE 断连丢步后 /tool-steps 仍可按会话回放）
                _append_tool_step(sid, {
                    "tool": ev.get("name"),
                    "ok": not bool(ev.get("denied", False)),
                    "args_digest": _args_digest[:120],
                    "output_digest": str(ev.get("output"))[:200],
                    "ts": _now,
                    "started_ts": _start,
                    "duration_ms": _dur_ms,
                })
            elif t == "done":
                # done.success 由轻引擎给（轮次耗尽 / 手动停止 = False）；旧事件无该键时按原口径兜底
                success = bool(ev.get("success", not ev.get("stopped")))
                final_answer = ev.get("answer") or ""
            elif t == "error":
                await q.put({"type": "error", "message": ev.get("message", "轻引擎错误")})
    finally:
        _gates.pop(sid, None)

    # 轮次耗尽 / 手动停止（success=False）绝不套「✅ 任务完成」——旧版把
    # "(达到最大轮次, 未得出最终答复)" 也包成绿色完成，是这次现场的直接症状。
    if final_answer and success and "不可用" not in final_answer:
        answer = f"✅ 任务完成（共 {rounds} 轮）\n\n{final_answer}"
    elif final_answer:
        answer = f"⚠️ {final_answer}"
    else:
        answer = "⚠️ 本轮无最终答复（达到最大轮次或工具被拒后无下文）"
    await q.put({"type": "token", "text": answer})
    s["messages"].append({"role": "assistant", "content": answer, "ts": time.time()})
    s["updated"] = time.time()
    _persist_sessions()
    await q.put({"type": "done", "answer": "", "success": success})


async def _run_orchestrate_task(sid: str, s: Dict[str, Any], task: str,
                                forced_pattern: str, q: asyncio.Queue):
    """2026-10-27 批 D: /orchestrate /agents 无头执行 — 真多 Agent JS 编排管线（非单 Agent ReAct）:
    LLM 写 JS Workflow 脚本（复用 ChatHandler._llm_write_workflow 的模板/契约/自检, 不重复造轮子）
    → run_claude_workflow（Node 多 Agent DAG; 快照自动落盘, JS 编排面板可查）。
    事件契约同 _run_light: progress token + 最终 done; cli/core 全部懒导入（AST 锁）。"""
    import os

    from cli.handlers.chat_handler import ChatHandler
    from core.multi_agent_v2.workflow import run_claude_workflow

    task_s = task.strip()
    await q.put({"type": "token", "text": "🔗 多 Agent JS 编排启动中: LLM 正在编写 JS Workflow 脚本…\n"})
    script = ""
    llm_generated = False
    if task_s.startswith("export const meta") or task_s.startswith("export default"):
        # CLI 同语义: 直接给 JS 脚本 → 直接执行
        script = task_s
    elif task_s.endswith(".js") and os.path.exists(task_s):
        with open(task_s, "r", encoding="utf-8") as f:
            script = f.read()
    else:
        handler = ChatHandler(cli=None)  # 无头实例: 编排方法不依赖 self.cli 状态（已核）
        if forced_pattern:
            handler._forced_pattern = forced_pattern
        script = await handler._llm_write_workflow(task_s)
        if script and not handler._validate_workflow_script(script, task_s):
            script = ""
        if not script:
            # 与 CLI 一致的单 Agent 兜底模板（LLM 不可用/脚本校验不过时不阻塞）
            task_safe = task_s[:300].replace("`", "\\`").replace("$", "\\$")
            # 2026-10-27: 兜底模板签名 bug — bridge.mjs L324 以 module.default()
            # 无参调用, agent/parallel 等是 globalThis 注入的全局 (bridge.mjs L118)。
            # 旧模板 main({ agent }) 在入口即 TypeError → 0 节点快照, 面板显 0 步。
            script = (
                "export const meta = { name: 'FallbackSingleAgent', description: '兜底单 Agent', phases: ['执行'] };\n"
                "export default async function main() {\n"
                f"  const out = await agent(`任务: {task_safe}`);\n"
                "  return out;\n"
                "}\n"
            )
        llm_generated = True
    workflow_args = None
    if os.path.isdir(task_s):
        # CLI 同语义: 本地目录 → 作为编排运行目录
        workflow_args = {"path": os.path.abspath(task_s)}
    try:
        wr = await run_claude_workflow(script, args=workflow_args)
        # 2026-10-27: LLM 生成的脚本撞 node SyntaxError（模型偶发写坏括号）→
        # 自愈一次: 重新生成 + 重跑（用户给的 JS/文件不重试, 避免覆盖用户脚本）
        if not wr.success and "SyntaxError" in (wr.error or "") and llm_generated:
            await q.put({"type": "token", "text": "🔧 脚本语法错误, 重新生成 JS Workflow…\n"})
            handler2 = ChatHandler(cli=None)
            if forced_pattern:
                handler2._forced_pattern = forced_pattern
            script2 = await handler2._llm_write_workflow(task_s)
            if script2 and handler2._validate_workflow_script(script2, task_s):
                wr = await run_claude_workflow(script2, args=workflow_args)
    except Exception as e:  # noqa: BLE001
        answer = f"❌ JS 编排执行失败: {type(e).__name__}: {str(e)[:200]}"
        await q.put({"type": "token", "text": answer})
        s["messages"].append({"role": "assistant", "content": answer, "ts": time.time()})
        s["updated"] = time.time()
        _persist_sessions()
        await q.put({"type": "done", "answer": answer, "success": False})
        return

    agent_calls = sum(p.agent_calls for p in wr.phases) if wr.phases else 0
    phases_txt = " → ".join(p.title for p in wr.phases) if wr.phases else "无阶段记录"
    if wr.success and wr.output:
        answer = (
            f"✅ 多 Agent JS 编排完成（{wr.elapsed:.1f}s, {agent_calls} 次子代理调用, "
            f"{phases_txt}）:\n\n{str(wr.output)[:2000]}"
        )
        success = True
    else:
        detail = wr.error or "无输出"
        failed = [f"- 阶段「{p.title}」: {(getattr(p, 'detail', '') or f'agent_calls={p.agent_calls}')[:120]}"
                  for p in (wr.phases or [])]
        if failed:
            detail += "\n阶段记录:\n" + "\n".join(failed)
        answer = f"⚠️ 编排未完全成功（{wr.elapsed:.1f}s）: {str(detail)[:500]}"
        success = False
    await q.put({"type": "token", "text": answer})
    s["messages"].append({"role": "assistant", "content": answer, "ts": time.time()})
    s["updated"] = time.time()
    _persist_sessions()
    await q.put({"type": "done", "answer": answer, "success": success})


@router.get("/sessions/{sid}/events")
async def events(sid: str):
    """SSE事件流"""
    s = _sessions.get(sid)
    if not s:
        raise HTTPException(404, "会话不存在")
    
    return StreamingResponse(
        sse_generator(sid),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"}
    )


@router.post("/sessions/{sid}/stop")
def stop(sid: str):
    """真取消在飞 _run_agent task（不只是改 status）"""
    s = _sessions.get(sid)
    if not s:
        raise HTTPException(404, "会话不存在")

    t = _tasks.get(sid)
    if t and not t.done():
        t.cancel()

    s["status"] = "idle"
    return {"stopped": True}


@router.post("/sessions/{sid}/regenerate")
async def regenerate(sid: str):
    """重新生成最后一条回复"""
    s = _sessions.get(sid)
    if not s:
        raise HTTPException(404, "会话不存在")
    
    if s["status"] == "running":
        raise HTTPException(409, "正在运行中")
    
    # 找到最后一条用户消息
    last_user_idx = -1
    for i in range(len(s["messages"]) - 1, -1, -1):
        if s["messages"][i]["role"] == "user":
            last_user_idx = i
            break
    
    if last_user_idx < 0:
        raise HTTPException(400, "无可重新生成的消息")
    
    last_message = s["messages"][last_user_idx]["content"]
    
    # 截断到最后一条用户消息
    s["messages"] = s["messages"][:last_user_idx + 1]
    _persist_sessions()
    
    # 重新启动（status 置 running + 登记 _tasks，与 chat 同口径：stop 可取消、刷新可感知）
    # 新回合重建队列（同 chat：清掉上回合残留终结事件，否则新订阅读到 stream_end 即断流）
    q = asyncio.Queue()
    _queues[sid] = q

    await q.put({"type": "start", "message": last_message})
    s["status"] = "running"
    task = asyncio.create_task(_run_agent(sid, last_message, q))
    _tasks[sid] = task
    task.add_done_callback(lambda t: _agent_task_done(sid, t))

    return {"regenerated": True}


@router.post("/sessions/{sid}/patch")
def patch_session(sid: str, req: PatchReq):
    s = _sessions.get(sid)
    if not s:
        raise HTTPException(404, "会话不存在")
    
    if req.model:
        s["model"] = req.model
    if req.auto_approve is not None:
        s["auto_approve"] = req.auto_approve
    if req.bot is not None:
        s["bot"] = req.bot
    if req.hidden is not None:  # 2026-11-25: 隐藏/恢复旗; 不改 status/updated（避免误标"最近写入"）
        s["hidden"] = bool(req.hidden)

    _persist_sessions()
    return {**s, "id": sid}


@router.get("/providers/health")
def provider_health():
    """M1.7 薄健康路由（设计稿 §4: 健康灯数据源, 只转发已有事实）。

    数据源 = log_llm_call 落账的 llm_latency.jsonl（本 build 按 model 分桶）
    + 本进程在飞回合数近似 inflight（build 无 per-provider inflight 闸/队列,
    queue_depth 如实为 0）。UI 15s 轮询出健康灯。
    """
    from api import observability

    rows = observability.provider_health_snapshot()
    inflight = sum(1 for t in _tasks.values() if not t.done())
    for r in rows:
        r["inflight"] = inflight
    return {"providers": rows, "inflight": inflight, "ts": time.time()}


@router.get("/sessions/{sid}/agents")
def session_agents(sid: str):
    """M1.7 活动抽屉（设计稿: 看着它干活）— 会话在飞后台子代理。

    事实源 = spawn.list_agents 的 live mailbox ∩ 父子登记（get_children），
    mailbox_digest 走 peek()（非破坏性, 不 drain）。信任模式下 task/orchestrate
    派出的后台子代理可见; 严格模式轻引擎不派子代理 → 恒空（UI 显示「无在飞」）。
    """
    from api import observability

    if sid not in _sessions:
        raise HTTPException(404, "会话不存在")
    agents = observability.session_live_agents(sid)
    return {"sid": sid, "agents": agents, "live": len(agents)}


@router.get("/sessions/{sid}/tool-steps")
def session_tool_steps(sid: str):
    """单会话工具步骤（账本 role=tool 行重建, 2026-10-25 任务#2）。

    信任模式 run_unified 零事件流 → 前端 done 后拉本端点回放运行步骤；
    严格模式有实时 tool 事件时前端优先用 live 版, 不重复拉。无记录 → []。
    """
    from api import extensions

    return extensions.list_tool_steps(sid)


class ApproveReq(BaseModel):
    tool_call_id: str
    decision: str = "allow"


@router.post("/sessions/{sid}/approve")
async def approve(sid: str, req: ApproveReq):
    """审批工具调用 — M1.6b 真化。

    UI 发 JSON body {tool_call_id, decision}（对齐 XlbApproveReq）。旧签名是裸
    str（FastAPI 解释为 query 参数）→ body 根本对不上，占位恒 approved:True。
    async def：在主事件循环里跑，gate.decide 的 Future.set_result 才合法
    （sync 端点走线程池，跨线程 set_result 不安全）。
    无待审批（会话不在严格模式 / 门已超时）→ approved:False，不 404。
    """
    s = _sessions.get(sid)
    if not s:
        raise HTTPException(404, "会话不存在")

    gate = _gates.get(sid)
    ok = gate.decide(req.tool_call_id, req.decision) if gate is not None else False
    logger.info(f"session {sid} approve {req.tool_call_id} -> {req.decision} (resolved={ok})")
    return {"approved": ok, "tool_call_id": req.tool_call_id, "decision": req.decision}


# ── M3 扩展广场：薄只读路由（数据源全部是已有事实，取数逻辑在 api/extensions.py；
#    降级空表 + note，绝不把 core 异常抛给 UI）──────────────────────────
@router.get("/extensions/plugins")
def extensions_plugins():
    from api import extensions
    return extensions.list_plugins()


@router.get("/extensions/tools")
def extensions_tools():
    from api import extensions
    return extensions.list_tools()


@router.get("/extensions/mcp")
def extensions_mcp():
    from api import extensions
    return extensions.list_mcp()


@router.get("/extensions/providers")
def extensions_providers():
    from api import extensions
    return extensions.list_providers()


@router.get("/extensions/bot-context")
def extensions_bot_context(user_id: str = "default_user"):
    """bot 面板「详情」三项（系统提示词/技能/记忆）真数据摘要。2026-11-24 替换「暂未开放」占位。"""
    from api import extensions
    return extensions.bot_context(user_id)


@router.get("/extensions/dashboard")
def extensions_dashboard():
    from api import extensions
    return extensions.dashboard()


@router.get("/extensions/orchestrate")
def extensions_orchestrate(limit: int = 3):
    """最近 N 次 orchestrate 的真实 DAG（账本 role=tool 行重建；limit 封顶 10）。"""
    from api import extensions
    return extensions.list_orchestrate(limit=max(1, min(limit, 10)))


@router.get("/extensions/orchestrate/run")
def extensions_orchestrate_run(ts: str = "", session_id: str = ""):
    """单次 run 的账本行全文（节点详情「查看全文」；(ts, session_id) 为 list 接口原样回传）。"""
    from api import extensions
    return extensions.get_orchestrate_run(ts, session_id)


@router.get("/extensions/workflow-runs")
def extensions_workflow_runs(limit: int = 5, bot: str = ""):
    """JS 编排运行快照（B1 2026-10-30: 支持 bot 参数按工作区过滤）。

    bot="" → 全部 bot 子目录混合；bot=<name> → 只读该 bot。
    """
    from api import extensions
    return extensions.list_workflow_runs(limit=max(1, min(limit, 20)), bot=bot)


@router.get("/extensions/dag-state")
def extensions_dag_state():
    """DAG 协作状态机实时视图（只读; live 优先, 磁盘快照兜底）。

    数据源单点 = api.extensions.dag_state_view（与侧栏看板同源, 不造第二份）。
    source=live 时是本进程活动状态机的真实内部态（含仲裁台账/预算视图/QUEUED）;
    source=snapshot 时是最近一次落盘快照（静态, note 里标注落盘时间）。
    """
    from api import extensions
    return extensions.dag_state_view()


@router.get("/extensions/dag-state/snapshots")
def extensions_dag_state_snapshots():
    """列出所有历史 DAG 状态机快照（run_id 列表 + mtime，新→旧）。

    供独立监控网页「历史运行」下拉选取；不依赖本进程活动状态机。
    """
    from api import extensions
    return extensions.list_dag_sm_snapshots()


@router.get("/extensions/dag-state/snapshot/{run_id}")
def extensions_dag_state_snapshot(run_id: str):
    """按 runId 获取特定 DAG 状态机快照（磁盘读取，不依赖本进程活动机）。

    404 若该 runId 下无有效 dag_sm.json。
    """
    from api import extensions

    snap = extensions.get_dag_sm_snapshot(run_id)
    if snap is None:
        raise HTTPException(
            status_code=404,
            detail=f"未找到 runId={run_id} 的 DAG 状态机快照",
        )
    return snap


def _snapshot_transition_count(snapshot: Any) -> int:
    """从 WS 快照取 transition_count（两种形状：顶层 / 嵌套 data 下）；缺失/非法 → 0。"""
    if not isinstance(snapshot, dict):
        return 0
    tc = snapshot.get("transition_count")
    if tc is None:
        data = snapshot.get("data")
        tc = data.get("transition_count") if isinstance(data, dict) else None
    try:
        return int(tc or 0)
    except (TypeError, ValueError):
        return 0


def _dag_ws_poll_interval() -> float:
    """跨进程磁盘轮询桥的轮询间隔（秒）；<=0 = 关闭桥（回滚旧行为）。

    env XIAOLEI_DAG_MONITOR_WS_POLL_S（默认 1.0；非法值回默认）。
    """
    raw = os.environ.get("XIAOLEI_DAG_MONITOR_WS_POLL_S")
    if raw is None:
        return 1.0
    try:
        return float(raw)
    except ValueError:
        return 1.0


@router.websocket("/extensions/dag-state/ws")
async def extensions_dag_state_ws(websocket: WebSocket):
    """DAG 状态机实时监控 WebSocket。

    查询参数 `?runId=xxx` 时：
      - 首连推送该 runId 的磁盘快照（而非本进程最新快照）；
      - 增量事件按客户端自行过滤（前端以 node_id 是否属于该 run 的 DAG 为准）；
      - **跨进程磁盘轮询桥**（2026-11-28 补）：编排进程的状态机事件进不了服务
        进程的 broadcaster，这里周期重读 dag_sm.json，transition_count 严格
        前进才推一次全量快照 → 跨进程执行期页面也能"连上就看、实时前进"。
    不带 runId 时行为不变：推本进程活动状态机（或最新磁盘快照）的全量快照，
    再订阅 state_machine.broadcaster 转发增量 DAGEvent；客户端断连时取消订阅。

    端点路径与前端 `useDagWs` 及独立监控网页同源，供 /orchestrate
    与 JS 编排的实时监控页面消费。
    """
    await websocket.accept()

    from api import extensions

    # runId 查询参数：指定监控哪个运行的状态机
    run_id = (websocket.query_params.get("runId") or "").strip() or None

    if run_id:
        first_disk = extensions.get_dag_sm_snapshot(run_id)
        snapshot = first_disk
        if snapshot is None:
            # 磁盘快照尚未落盘（页面在 build_and_arm 后立即打开，节点尚未完成）→
            # 回落到本进程活动状态机，确保页面能立即看到 DAG 拓扑和节点状态。
            snapshot = extensions.get_dag_state_snapshot()
            if snapshot is None:
                snapshot = {
                    "has_data": False,
                    "source": "snapshot",
                    "note": f"未找到 runId={run_id} 的 DAG 状态机快照（可能尚未落盘或已过期）",
                    "states": {}, "roles": {}, "ready": [], "queued": [],
                    "tickets": {}, "arbitrations": {}, "budget_view": {},
                    "transition_count": 0, "is_terminal": False, "run_id": run_id,
                }
            else:
                snapshot["run_id"] = run_id
    else:
        snapshot = extensions.get_dag_state_snapshot()
    await websocket.send_json({"type": "snapshot", "data": snapshot})

    # send_lock：broadcaster 转发与磁盘轮询桥可能交替写同一连接，锁住发送
    # 防两个 send_json 交错（Starlette WebSocket 非线程/多协程并发安全）。
    send_lock = asyncio.Lock()

    async def forward(event):
        # 若指定了 runId，前端自行按 node_id 过滤；此处透传全部事件，不在服务端做
        # 节点→runId 的反向索引（避免耦合 broadcaster 与 run_id 上下文）。
        async with send_lock:
            await websocket.send_json(
                {
                    "type": "event",
                    "event": {
                        "kind": event.kind,
                        "node_id": event.node_id,
                        "payload": dict(event.payload),
                    },
                }
            )

    extensions.dag_ws_subscribe(forward)

    # ── 跨进程磁盘轮询桥（2026-11-28「执行中监控页 节点:0/未连接」第二现场根因）──
    # 实时事件只活在**本进程**的状态机 broadcaster：CLI /orchestrate 的状态机跑在
    # 编排进程里，只当页面服务器的 :8001 服务进程收不到任何增量事件 → 带 runId
    # 的连接停留在"首连那一刻的快照"，页面全得靠 5s REST 轮询，执行中观感"没数据"。
    # orchestrator 每次 transition 都会把 dag_sm.json 落盘，这里周期重读，
    # transition_count 严格前进才推全量快照（tc 不前进 = 内容没变，零重复推送；
    # 同进程 broadcaster 已推过的新事件与桥推送撞车时页面 applySnapshot 幂等重画）。
    # 间隔 = _dag_ws_poll_interval()（env XIAOLEI_DAG_MONITOR_WS_POLL_S 默认 1.0；
    # <=0 关桥 = 回滚旧行为）。
    # tc 门基线取**该 runId 自己的磁盘快照**（first_disk）；首连快照来自回落面
    # （本进程活动机 / 最近一次运行 / 占位）时 tc 可能高于本 run 自己的 tc ——
    # 用回落面 tc 当基线会把本 run 的首推全压掉（e2e 现场复现过），一律从 0 起。
    bridge_task = None
    if run_id and _dag_ws_poll_interval() > 0:
        last_tc = _snapshot_transition_count(first_disk) if first_disk is not None else 0

        async def _disk_bridge():
            nonlocal last_tc
            try:
                while True:
                    await asyncio.sleep(_dag_ws_poll_interval())
                    s = extensions.get_dag_sm_snapshot(run_id)
                    if s is None:
                        continue
                    tc = _snapshot_transition_count(s)
                    if tc <= last_tc:
                        continue
                    last_tc = tc
                    async with send_lock:
                        await websocket.send_json({"type": "snapshot", "data": s})
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 连接已死等 → 桥静默退出
                return

        bridge_task = asyncio.create_task(_disk_bridge())

    try:
        # 保持连接；客户端断连会抛 WebSocketDisconnect；服务端不主动发 ping，
        # 靠前端/中间件超时判定连通性。
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:  # noqa: F841 客户端主动断连，正常退出
        pass
    finally:
        extensions.dag_ws_unsubscribe(forward)
        if bridge_task is not None:
            bridge_task.cancel()


__all__ = ["router"]