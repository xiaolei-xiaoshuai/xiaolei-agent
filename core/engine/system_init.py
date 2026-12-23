"""系统初始化器 — 提取自 main.py 的 init_system()"""
import asyncio
import importlib
import logging
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)


class SystemInitializer:
    """系统核心组件初始化器，每步独立方法。"""

    def __init__(self, app, ctx):
        self.app = app
        self.ctx = ctx
        self.env_status = {}

    async def initialize(self):
        """执行全部初始化步骤。"""
        self.ctx.startup_time = time.time()
        await self._step_register_tools()
        await self._step_init_dispatcher_and_plugins()
        # c12fb53 删码遗留: _step_init_concurrent_processor / _step_init_task_planner
        # (V1 任务系统, core.tasks.* 已删) 的方法体随删码移除, 调用行漏删 → 首启即
        # AttributeError。守卫: tests/regress/test_regress_system_init_no_dangling_steps.py
        await self._step_init_other_components()
        # c12fb53/c8140011 遗留: _step_init_task_scheduler (core/tasks/task_scheduler.py
        # 仅被本启动钩子消费, 无外部消费者; 其 import 的 circuit_breaker 除它外零引用)
        # → 死链, 摘调用行 + 删文件 (见 chore/core-deadcode-cleanup)
        await self._step_config_driven_services()
        await self._step_init_database()
        await self._step_init_feedback_hub()
        await self._step_inject_handler_refs()
        # c8140011 遗留: _step_inject_task_interface_refs (task_execution_interface
        # 仅被本钩子注入, 无外部消费者) → 死链, 摘调用行 (同 _step_init_task_scheduler)
        await self._step_check_env()
        self._log_summary()

    async def _step_register_tools(self):
        # 2026-12-02 Phase 1: 必须在 discover_all() 之前把 .mcp.json 的
        # computer/agent-browser 接入 mcp_client —— 热展开在 discover_all 里跑，
        # 接晚了工具就进不了表 (首轮实测接入在展开之后, 14+29 工具全部缺席)。
        try:
            from core.mcp.plugin_bridge import connect_automation_mcp_servers
            a_conn, a_fail = await connect_automation_mcp_servers()
            if a_conn:
                logger.info(f"自动化MCP接入: {a_conn}")
            if a_fail:
                logger.warning(f"自动化MCP接入失败（非致命）: {a_fail}")
        except Exception as e:
            logger.warning(f"自动化MCP桥接失败（非致命）: {e}")
        try:
            from core.multi_agent_v2.tools.tool_registry import get_tool_registry
            reg = get_tool_registry()
            await reg.discover_all()
            logger.info("V2 ToolRegistry 工具发现完成 (%d 个)", reg.count)
        except Exception as e:
            logger.warning("V2 ToolRegistry 发现失败: %s", e)
        try:
            from tools.tool_manager import register_all_skills
            register_all_skills()
            logger.info("ToolManager 内置工具注册完成（兼容路径）")
        except Exception as e:
            logger.debug("ToolManager 注册跳过: %s", e)

    async def _step_init_dispatcher_and_plugins(self):
        try:
            # P0-1: 新系统启动通电 — 抽成共享函数 boot_plugin_layer (CLI 也调同一入口)
            try:
                from core.plugin_registry import boot_plugin_layer, get_plugin_manager
                _boot = await boot_plugin_layer()
                pm = get_plugin_manager()
                self.ctx.plugin_state = _boot.get("_state") or pm.get_state()
                _conf = _boot.get("conflicts") or []
                _skipped = _boot.get("tools") or {}
                logger.info(
                    "插件工具已并入 V2 ToolRegistry (%d 个, 门控后)%s",
                    len(_skipped), f", 拒绝覆盖内置: {_conf}" if _conf else "",
                )
            except Exception as e:
                logger.warning("PluginRegistry 激活失败（非致命）: %s", e)

            # 连接插件注册的 MCP 服务器
            try:
                from core.mcp.plugin_bridge import connect_all_plugin_mcp_servers
                connected, failed = await connect_all_plugin_mcp_servers()
                logger.info(f"插件MCP连接: {len(connected)} 成功, {len(failed)} 失败")
            except Exception as e:
                logger.warning(f"插件MCP桥接失败（非致命）: {e}")
        except Exception as e:
            logger.error("Plugin加载失败: %s", e, exc_info=True)

    async def _step_init_other_components(self):
        components = [
            ("TaskProcessor", "core.tasks.task_processor", "task_processor"),
            ("自主搜索引擎", "core.search.rag_search_engine", "RAGSearchEngine"),
            # 已移除: ("监控管理器", "core.monitoring", "monitoring_manager"),  # DEPRECATED
        ]
        for name, module, obj in components:
            try:
                mod = importlib.import_module(module)
                instance = getattr(mod, obj)() if callable(getattr(mod, obj)) else getattr(mod, obj)
                if name == "监控管理器":
                    instance.start()
                elif name == "内存优化器":
                    instance.start()
                logger.info(f"{name}初始化完成")
            except Exception as e:
                logger.error(f"{name}初始化失败: {e}", exc_info=True)

    async def _step_config_driven_services(self):
        try:
            from .config_loader import (
                auto_connect_mcp_servers,
                register_agents_from_config,
            )
            asyncio.create_task(auto_connect_mcp_servers())
            logger.info("配置驱动MCP服务器自启任务已提交")
            agents = register_agents_from_config()
            if agents:
                logger.info(f"配置驱动Agent注册完成: {len(agents)} 个")
        except Exception as e:
            logger.warning("配置驱动加载失败: %s", e)

    async def _step_init_database(self):
        try:
            from core.database import init_db
            init_db()
            self.ctx.db_initialized = True
            logger.info("MySQL 数据库初始化完成")
        except Exception as e:
            self.ctx.db_initialized = False
            logger.warning("MySQL 数据库初始化失败（系统仍可运行）: %s", e)

    async def _step_init_feedback_hub(self):
        """方案C: 注册 3 个 sink wrapper 到 FeedbackHub（不改原机制）"""
        try:
            from core.learning.feedback import get_hub
            from core.learning.reflection import ReviewerSink, EvolutionSink, MemorySink
            hub = get_hub()
            # 包装原机制 - 不改它们的实现
            import core.auto_reviewer as ar_mod
            import core.memory.self_evolution as se_mod
            import core.memory.memory_middleware as mw_mod
            hub.register(ReviewerSink(ar_mod))
            hub.register(EvolutionSink(se_mod))
            hub.register(MemorySink(mw_mod))
            self.ctx.feedback_hub = hub
            logger.info(f"FeedbackHub 初始化完成，已注册 {len(hub.sinks)} 个 sink")
        except Exception as e:
            logger.warning(f"FeedbackHub 初始化失败（系统仍可运行）: {e}", exc_info=True)

    async def _step_inject_handler_refs(self):
        try:
            from core.handlers import set_global_refs
            set_global_refs(None, None, None, self.ctx.db_initialized)
            logger.info("Handlers 全局引用设置完成")
        except Exception as e:
            logger.error("Handlers 全局引用设置失败: %s", e, exc_info=True)

    async def _step_check_env(self):
        try:
            from .check_env import check_env
            self.env_status = check_env()
            if not self.env_status.get("llm_ok"):
                logger.warning("LLM 未配置 — 聊天/代码生成/反思将不可用")
                logger.warning("请在 .env 中设置 ZHIPU_API_KEY 或 LLM_API_KEY")
        except Exception:
            pass

    def _log_summary(self):
        uptime = time.time() - self.ctx.startup_time
        logger.info("=" * 60)
        logger.info("  小雷版小龙虾 AI Agent v3.4.0 启动成功！")
        logger.info("  初始化耗时: %.2fs | DB: %s | LLM: %s", uptime,
                    "OK" if self.ctx.db_initialized else "OFF",
                    "OK" if self.env_status.get("llm_ok") else "未配置")
        logger.info("=" * 60)