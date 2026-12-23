"""小雷版小龙虾 AI Agent 系统 - 主入口

工业级 FastAPI 应用，提供 RESTful API、WebSocket、系统监控等。
Version: 3.4.0
"""
import asyncio
import logging
import os
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Optional

from core.engine.dotenv_loader import load_credential_env
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

load_credential_env(project_env=Path(__file__).resolve().parent / ".env")

# ---------------------------------------------------------------------------
# 日志配置
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 系统初始化
# ---------------------------------------------------------------------------
from core.engine.system_init import SystemInitializer


async def init_system() -> None:
    # 修复 #005: 加异常保护 — 其他 startup 步骤都有 try/except，唯独 init_system 是裸调
    try:
        await SystemInitializer(app, ctx).initialize()
    except Exception as e:
        logger.error(f"init_system 失败: {e}", exc_info=True)
        # 不 raise — 让应用继续启动，但 ctx.db_initialized 等标志位可能是 False
        # 下游应该检查 ctx.db_initialized 来决定是否能用 DB 功能


# ---------------------------------------------------------------------------
# Lifespan 上下文管理器（替代旧的 on_event 模式）
# ---------------------------------------------------------------------------
from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期 — startup/yield/shutdown"""
    await init_system()

    # WebSocket 心跳检测
    try:
        from api.routes.chat_ws import manager
        await manager.start_heartbeat_check()
        logger.info("WebSocket 心跳检测已启动")
    except Exception as e:
        logger.warning("WebSocket 心跳检测启动失败: %s", e)

    # 加载短期记忆（文件式存储，无需显式加载，按需读取）

    # 文件 watcher
    try:
        from core.watcher_setup import setup_file_watcher
        setup_file_watcher(app)
    except Exception as e:
        logger.warning("文件watcher启动失败: %s", e)

    # 外层循环 watch 驱动（默认关；XIAOLEI_WEB_LOOP_WATCH 置位才起常驻 tick）
    try:
        from api.routes.goal_loop import start_watch_driver
        start_watch_driver()
    except Exception as e:
        logger.warning("外层循环 watch 驱动启动失败: %s", e)

    # 定时调度器（默认关；XIAOLEI_SCHEDULER=1 置位才起常驻 tick）
    try:
        from api.scheduler import start_if_env
        start_if_env()
    except Exception as e:
        logger.warning("定时调度器启动失败: %s", e)

    # agent-browser 帧流桥接（照 OMB browser-live：daemon .stream 端口 → WS screencast
    # → core 帧总线 → 8801 实时画面）。XIAOLEI_BROWSER_STREAM=0 可关；daemon 未起时静默轮询。
    try:
        if os.environ.get("XIAOLEI_BROWSER_STREAM", "1").strip().lower() not in {"0", "off", "false", "no"}:
            from core.services.browser_stream import browser_stream
            await browser_stream.start()
            logger.info("agent-browser 帧流桥接已启动 (session=%s)", browser_stream.session)
    except Exception as e:
        logger.warning("agent-browser 帧流桥接启动失败: %s", e)

    # agent 独立屏帧流（2026-12-02）：把一块专属 display 的画面持续推到
    # agent-display 频道，网页看板可实时观察。XIAOLEI_DISPLAY_STREAM=0 可关；
    # XIAOLEI_AGENT_DISPLAY_ID=<id> 指定用哪块屏（默认非主屏，兼容 BetterDisplay 虚拟屏）。
    try:
        if os.environ.get("XIAOLEI_DISPLAY_STREAM", "1").strip().lower() not in {"0", "off", "false", "no"}:
            from core.services.display_stream import display_stream
            await display_stream.start()
            logger.info("agent 独立屏帧流已启动 (display=%s)", display_stream._display_id)
    except Exception as e:
        logger.warning("agent 独立屏帧流启动失败: %s", e)

    yield   # ← 应用开始服务请求

    # ── shutdown ──
    try:
        from api.routes.goal_loop import stop_watch_driver
        stop_watch_driver()
    except Exception as e:
        logger.warning("外层循环 watch 驱动停止失败: %s", e)

    try:
        from api.scheduler import scheduler
        scheduler.stop()
    except Exception as e:
        logger.warning("定时调度器停止失败: %s", e)

    try:
        from core.services.browser_stream import browser_stream
        await browser_stream.stop()
    except Exception as e:
        logger.warning("agent-browser 帧流桥接停止失败: %s", e)

    try:
        from api.routes.chat_ws import manager
        await manager.stop_heartbeat_check()
        logger.info("WebSocket 心跳检测已停止")
    except Exception as e:
        logger.warning("WebSocket 心跳检测停止失败: %s", e)

    try:
        from core.watcher_setup import shutdown_file_watcher
        shutdown_file_watcher(app)
    except Exception as e:
        logger.warning("文件watcher停止失败: %s", e)


# ---------------------------------------------------------------------------
# FastAPI 应用
# ---------------------------------------------------------------------------
app = FastAPI(
    title="小雷版小龙虾 AI Agent",
    version="3.4.0",
    description="工业级 AI Agent 系统 - 意图识别 / 多步任务 / 工作流自动化 / 用户管理",
    lifespan=lifespan,
)

# CORS — 修复 #007: 修复浏览器规范冲突
# 浏览器规范：当 allow_credentials=True 时，allow_origins 不能是 "*"
# 解决方案：开发环境用显式列表（localhost 多端口），生产环境从 env 读
import os as _cors_os
_dev_origins = [
    "http://localhost:8001", "http://127.0.0.1:8001",
    "http://localhost:5500", "http://127.0.0.1:5500",  # Live Server
    "http://localhost:3000", "http://127.0.0.1:3000",
    "http://localhost:5173", "http://127.0.0.1:5173",  # Vite
]
_prod_origins = _cors_os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if _cors_os.getenv("CORS_ALLOWED_ORIGINS") else []
is_dev = _cors_os.getenv("DEV_MODE", "false").lower() == "true"
allow_origins = _dev_origins if is_dev else (_prod_origins or _dev_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 静态文件
static_dir = Path(__file__).parent / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    logger.info("静态文件目录已挂载: %s", static_dir)
else:
    logger.warning("静态文件目录不存在: %s", static_dir)

# 网页版 dist 静态资源（供 /index-xlb.html 的 React app 加载 JS/CSS/字体）
_dist_assets_dir = Path(__file__).parent / "ui" / "omb" / "dist" / "assets"
if _dist_assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(_dist_assets_dir)), name="dist_assets")
    logger.info("dist 静态资源目录已挂载: %s", _dist_assets_dir)
else:
    logger.warning("dist 静态资源目录不存在: %s", _dist_assets_dir)

# DAG 监控独立页面 — 供 cli.py /orchestrate 在编排期间自动打开浏览器查看
_dag_monitor_path = Path(__file__).parent / "ui" / "omb" / "dag-monitor.html"


@app.get("/dag-monitor.html")
async def dag_monitor_page():
    if _dag_monitor_path.exists():
        return FileResponse(str(_dag_monitor_path))
    return JSONResponse({"detail": "dag-monitor.html not found"}, status_code=404)

# 网页版正式入口 — 小雷版 Agent 唯一正统网页版：http://127.0.0.1:8801/index-xlb.html
_index_xlb_path = Path(__file__).parent / "ui" / "omb" / "dist" / "index-xlb.html"


@app.get("/index-xlb.html")
async def index_xlb_page():
    if _index_xlb_path.exists():
        return FileResponse(str(_index_xlb_path))
    return JSONResponse({"detail": "index-xlb.html not found"}, status_code=404)

# 前端页面路由 — 统一由 api/pages.py 提供
# main.py 不再重复注册 /、/chat、/coze 等页面路由


# ---------------------------------------------------------------------------
# 全局状态（AppContext 模式）
# ---------------------------------------------------------------------------
@dataclass
class AppContext:
    """
    应用级依赖容器 (System A 版)。

    V1 旧字段 (已移除):
      - ctx.dispatcher = SkillDispatcher()           # System B, 已删除
      - ctx.processor  = ConcurrentTaskProcessor()   # V1 任务系统，已删除
      - ctx.planner    = TaskPlanner()              # V1 任务系统，已删除

    System A (V2) 仅保留:
      - db_initialized: 数据库初始化标记
      - startup_time: 启动时间戳
    """
    dispatcher: Optional[Any] = None  # 兼容占位，System A 无中央 dispatcher
    processor: Optional[Any] = None   # 兼容占位
    planner: Optional[Any] = None     # 兼容占位
    db_initialized: bool = False
    startup_time: float = 0.0

ctx = AppContext()

# ---------------------------------------------------------------------------
# 请求日志中间件
# ---------------------------------------------------------------------------
@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    start = time.time()
    method, path = request.method, request.url.path
    try:
        response = await call_next(request)
    except Exception as exc:
        elapsed = time.time() - start
        logger.error("请求异常 %s %s (%.3fs): %s", method, path, elapsed, exc)
        return JSONResponse(status_code=500, content={"detail": "内部服务器错误"})
    elapsed = time.time() - start
    logger.info("%s %s → %d (%.3fs)", method, path, response.status_code, elapsed)
    return response

# ---------------------------------------------------------------------------
# 路由注册
# ---------------------------------------------------------------------------
from api.route_manager import register_routes, mount_route, unmount_route
register_routes(app)

# 注册session适配器（前端需要的接口）
from api.routes.session_adapter import router as session_router
app.include_router(session_router)

# 跨设备/多服务器网页端入口（2026-12-06 P0）：把 mDNS/配对码/bot 包 service 接到 HTTP
from api.routes.devices import router as devices_router
app.include_router(devices_router)

# bot 档案家（2026-12-10 第 4 部分 P0）：~/.xiaolei/bots/<id>.json + <id>.memory.md，
# 执行层装配（soul/记忆注入 + 模型缺省）在 session_adapter 侧消费 api.routes.bots
from api.routes.bots import router as bots_router
app.include_router(bots_router)

# MCP 服务器网页端管理（2026-12-06 P0）：可添加/删除/启停/连接
from api.routes.mcp_admin import router as mcp_admin_router
app.include_router(mcp_admin_router)

# ~/.xiaolei 统一数据总线（2026-12-06 P0）：网页端与 CLI/桌面端共用用户态数据目录
from api.routes.xiaolei import router as xiaolei_router
app.include_router(xiaolei_router)

# BOT 大圈（群）路由：P0 基础层（core/group + /api/groups*）
# T1 投递/唤醒、T2 群视图、T3 LLM 自动路由均建在此契约上
from api.routes.group import router as group_router
app.include_router(group_router)

# BOT 大圈 T6：群 swarm 编排端点（POST /api/groups/{gid}/swarm[+/resume]）。
# 端点默认被 env XIAOLEI_GROUP_SWARM=1 门控（未开 → 403 明确文案，与 T6 模块内开关同源）。
from api.routes.swarm import router as swarm_router
app.include_router(swarm_router)

# 外层循环（/goal 一次性 · /loop 事件触发）网页能力：LoopManager 薄路由 + 默认关的常驻驱动。
# 驱动 start/stop 由 lifespan 本地 import 调用（默认 XIAOLEI_WEB_LOOP_WATCH 未置位 → no-op），
# 手动 POST /api/goal-loop/loops/{id}/tick 不受该开关限制（对齐 CLI 红线）。
from api.routes.goal_loop import router as goal_loop_router
app.include_router(goal_loop_router)

# 定时调度 REST 路由（/api/schedule/*；背景派发默认关，XIAOLEI_SCHEDULER=1 开）
from api.routes.schedule import router as schedule_router
app.include_router(schedule_router)

# 外部 Webhook 触发（原生 /webhook/* 保留；另挂 /api/webhook/* 别名，供 8801 同源
# 网关反代 /api/* 时网页版自动化面板可达——网关只反代 /api/ 前缀）。
from api.routes.webhook import router as webhook_router
app.include_router(webhook_router)
app.include_router(webhook_router, prefix="/api", include_in_schema=False)

# turn 级影子 git 快照/回滚（/api/checkpoints/*；restore 须 confirm:true）
from api.routes.checkpoints import router as checkpoints_router
app.include_router(checkpoints_router)

# Item 7: REST 层 — 暴露 Agent 执行能力（/api/agents/*, /api/tools/*）
from api.routes.rest_agent import router as rest_agent_router
app.include_router(rest_agent_router)

# 网页实时画面（Browser Live 帧总线 + 人机互斥锁；REST/WS 均走 /api/live/*）
from api.routes.live import router as live_router
app.include_router(live_router)

# T1 群投递：把基础层的投递钩子槽位接到实现上
# （运行中后台子代理 → mailbox 追加；空闲会话 → 唤醒新 ReAct 轮；结果写回群流）。
# register() 幂等，重复导入/热重载不会叠钩子。
from core.group import delivery as group_delivery
group_delivery.register()

# ---------------------------------------------------------------------------
# HTML 页面端点
# ---------------------------------------------------------------------------
from api.pages import router as pages_router
app.include_router(pages_router)

# 2026-12-10 P0: dist 根兜底静态（public/ 拷来的 mascot-*/app-icon 等在 dist 根,
# /assets 只挂了 assets/ 子目录 → 根下文件全 404, 群视图 bot 形象破图）。
# 必须放在所有路由注册之后: Starlette 按注册序匹配, Mount("/") 对一切路径前缀命中,
# 放早了会遮蔽其后注册的 /api/*、/index-xlb.html、/dag-monitor.html。
# 放在最后 = 只有未命中项才落到这里; html=False 防 / 误出 index.html;
# StaticFiles 只服务 dist 目录（.. 由框架挡）。
_dist_root_dir = Path(__file__).parent / "ui" / "omb" / "dist"
if _dist_root_dir.exists():
    app.mount("/", StaticFiles(directory=str(_dist_root_dir), html=False), name="dist_root")
    logger.info("dist 根静态目录已挂载: %s", _dist_root_dir)

# ---------------------------------------------------------------------------
# 启动入口
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("AGENT_PORT", "8001"))
    host = os.getenv("AGENT_HOST", "0.0.0.0")
    log_level = os.getenv("LOG_LEVEL", "info")
    reload = os.getenv("DEV_MODE", "false").lower() == "true"
    # 修复 #008: 补全 6 个目录，漏的 cli/mcp/config/prompts/plugin/infrastructure 之前都列在二阶段扫描计划里
    reload_dirs = ["api", "core", "tools", "cli", "mcp", "config", "prompts", "plugin", "infrastructure"] if reload else None

    logger.info("=" * 70)
    logger.info("🚀 小雷版小龙虾 AI Agent v3.4.0")
    logger.info("=" * 70)
    logger.info(f"📡 服务地址: http://{host}:{port}")
    logger.info(f"🔧 日志级别: {log_level}")
    logger.info(f"♻️  热重载: {'✅ 已启用' if reload else '❌ 未启用'}")
    logger.info(f"📂 重载目录: {', '.join(reload_dirs) if reload_dirs else 'N/A'}")
    logger.info("=" * 70)

    # 修复 #009: 端口冲突时给清晰提示 + 可选自动 +1 重试
    actual_port = port
    max_port_attempts = int(os.getenv("MAX_PORT_ATTEMPTS", "0"))  # 0=不重试
    for attempt in range(max_port_attempts + 1):
        try:
            uvicorn.run(
                app, host=host, port=actual_port, log_level=log_level,
                reload=reload, reload_dirs=reload_dirs,
            )
            break
        except OSError as e:
            # 端口占用 (errno 48) 或绑定失败
            if "address already in use" in str(e).lower() or "errno 98" in str(e).lower() or "errno 48" in str(e).lower():
                if attempt < max_port_attempts:
                    actual_port += 1
                    logger.warning(f"端口 {actual_port - 1} 被占用，自动尝试 {actual_port}")
                    continue
                logger.error(
                    f"❌ 端口 {port} 被占用（已尝试 {max_port_attempts} 次失败）。\n"
                    f"   建议：\n"
                    f"   1) lsof -i :{port} 找占用进程并 kill\n"
                    f"   2) 改环境变量 AGENT_PORT={port + 1}\n"
                    f"   3) 设 MAX_PORT_ATTEMPTS=5 让程序自动找下一个空端口"
                )
                raise
            raise
        except KeyboardInterrupt:
            logger.info("\n👋 服务已停止")
        except Exception as e:
            logger.error(f"❌ 服务启动失败: {e}")
            raise
