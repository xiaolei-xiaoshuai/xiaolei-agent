"""
MiddlewareChain — 模块化中间件管道

将 Agent 的 ReAct 执行流程拆分为多个可组合的中间件阶段。
每个中间件可拦截 on_start / on_llm_invoke / on_tool_invoke / on_plan_check / on_tool_end / on_wrap_tool_call / on_finish
七个生命周期钩子，实现关注点分离。
"""

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Literal, Optional

from core.multi_agent_v2.tools.json_util import safe_parse_json

if TYPE_CHECKING:
    from .context_budget import ContextBudgetManager

logger = logging.getLogger(__name__)


@dataclass
class ObservationMessage:
    """结构化观察消息 — 官方 ReAct 模式的 Observation 阶段产出

    对应官方 ReAct: Thought → Action → Observation → Thought...
    Observation 必须是结构化的环境返回，包含工具执行的完整信息，
    并自动生成摘要供下一轮 Thought 直接使用。
    """
    tool_name: str
    arguments: Dict[str, Any]
    result: Any
    success: bool
    error: Optional[str] = None
    summary: str = ""  # 自动生成的观察摘要，供 LLM 快速理解
    timestamp: float = field(default_factory=time.time)
    tool_call_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """转为可序列化的字典（用于存入 conversation_history）"""
        return {
            "role": "observation",
            "tool_call_id": self.tool_call_id,
            "name": self.tool_name,
            "content": {
                "tool": self.tool_name,
                "arguments": self.arguments,
                "result": self.result,
                "success": self.success,
                "error": self.error,
                "summary": self.summary,
                "timestamp": self.timestamp,
            }
        }

    @classmethod
    def from_tool_result(cls, tool_name: str, arguments: Dict, result: Dict,
                         tool_call_id: str = "") -> "ObservationMessage":
        """从工具执行结果创建 ObservationMessage"""
        ok = result.get("success", False)
        error = None
        if not ok:
            error = str(result.get("result", {}).get("error", "")
                        or result.get("result", "")
                        or "工具执行失败")[:500]

        # 自动生成摘要
        summary = cls._generate_summary(tool_name, arguments, result, ok)

        return cls(
            tool_name=tool_name,
            arguments=arguments,
            result=result.get("result", {}),
            success=ok,
            error=error,
            summary=summary,
            tool_call_id=tool_call_id,
        )

    @staticmethod
    def _generate_summary(tool_name: str, arguments: Dict, result: Dict, success: bool) -> str:
        """生成观察摘要 — 单行，供 LLM 快速掌握关键信息"""
        try:
            args_summary = ""
            if tool_name == "read_file":
                args_summary = f"读取 {arguments.get('path', '')}"
            elif tool_name == "write_file":
                args_summary = f"写入 {arguments.get('path', '')}"
            elif tool_name == "edit_file":
                args_summary = f"编辑 {arguments.get('path', '')}"
            elif tool_name == "execute_shell":
                cmd = arguments.get('command', '')
                args_summary = f"执行: {cmd[:60]}"
            elif tool_name == "execute_python":
                args_summary = f"运行 Python 代码"
            elif tool_name == "fetch_url":
                args_summary = f"获取 {arguments.get('url', '')}"
            elif tool_name == "web_search":
                args_summary = f"搜索: {arguments.get('query', '')}"
            elif tool_name == "search_files":
                args_summary = f"搜索文件: {arguments.get('pattern', '')}"
            elif tool_name == "task":
                args_summary = f"派发子任务: {arguments.get('description', '')[:50]}"
            elif tool_name == "orchestrate":
                args_summary = f"编排任务: {arguments.get('task', '')[:50]}"
            else:
                args_summary = f"{tool_name}({list(arguments.keys())})"

            if success:
                res = result.get("result", {})
                if isinstance(res, dict):
                    # 尝试提取关键结果
                    if "content" in res:
                        content_preview = str(res["content"])[:100]
                        return f"✓ {args_summary} → {content_preview}"
                    elif "files" in res:
                        return f"✓ {args_summary} → 返回 {len(res['files'])} 个文件"
                    elif "data" in res:
                        return f"✓ {args_summary} → 数据获取成功"
                    else:
                        return f"✓ {args_summary} → 成功"
                else:
                    return f"✓ {args_summary} → {str(res)[:100]}"
            else:
                return f"✗ {args_summary} → 失败: {error}"
        except Exception:
            return f"{'✓' if success else '✗'} {tool_name} 执行{'成功' if success else '失败'}"


@dataclass
class ThoughtMessage:
    """显式思考消息 — 记录 LLM 的推理过程，便于回溯和压缩保留"""
    content: str
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role": "thought",
            "content": self.content,
            "timestamp": self.timestamp,
        }


@dataclass
class PlanStep:
    """单个计划步骤"""

    index: int
    description: str
    status: str = "pending"  # pending / running / done / failed
    tool_names: List[str] = field(default_factory=list)  # 预计使用的工具名
    result_summary: str = ""
    postconditions: List[str] = field(default_factory=list)
    # ponytail: 完成契约 — 字符串列表，标记 done 前全部满足
    # "file_exists:/path" — 文件必须在磁盘上存在
    # "tool_called:name"  — 工具 name 必须成功调用过
    # ── 4.5 血缘 (2026-12-05 交接报告 §4.5): 区分「原计划的」还是「执行中冒出来的」──
    # 新增的 PlanStep 必须带 origin="discovered" + 发现轮次 + 触发依据，
    # 进度账才能把「基线项」和「含新增项」分开算（双计数），TUI 也能标注。
    origin: str = "planned"  # planned=批准计划自带 / discovered=执行中动态新增
    discovered_at_round: int = 0  # 发现时 react_depth（0=原计划步骤）
    evidence: str = ""  # 触发依据（发现当轮最后一次成功的工具名等，best-effort）


@dataclass
class RunContext:
    """ReAct 执行上下文 — 包含配置+状态+运行时"""

    # ── 执行配置（一次性设置，执行中不变）──
    task_description: str
    max_iterations: int = 50  # 2026-11-18 方案 A: 10 → 50 (取消 15 步硬上限)
    trace: Any = None
    tool_defs: Optional[List[Dict]] = None
    is_code_task: bool = False
    model_override: Optional[str] = None
    personality_prompt: str = ""
    # 修复 #003: 加 user_id 字段 — 透传用户身份用于记忆归因 + 反馈归因
    user_id: str = ""
    # P2-2: 会话级分桶 key — 同 session 去重判定自包含, 跨会话不互相影响
    session_id: str = ""
    # T1 (2026-11-05): 编排域操作账本归因 — 仅 orchestrator._execute_agent 的
    # task context 带这三个键 → 非空 = 编排会话, 工具成功路径入 SharedBus 账本;
    # 全空 = 非编排 (主代理/子代理 spawn/直接调用) → 不入账 (防污染账本)。
    agent_id: str = ""
    node_label: str = ""
    role: str = ""
    # P1 (2026-11-15): 思考模式开关 — 由 CLI /think 命令设置，控制是否向 system
    # prompt 注入 thinking 模块（thinking.txt）。默认 False（关闭）。
    thinking_mode: bool = False
    # ── Base Skill 集成 ──
    skill_personality: str = ""
    tool_preference: set = field(default_factory=set)
    guidance: str = ""
    # Agent 类型工具约束
    allowed_tools: Optional[List[str]] = None  # 工具白名单（None=不限制）
    disallowed_tools: Optional[List[str]] = None  # 工具黑名单
    profile: Dict[str, Any] = field(
        default_factory=lambda: {
            "use_shared_bus": True,
            "use_memory_store": False,
        }
    )

    # ── 工具发现缓存（on_start 发现，on_llm_invoke 筛选）──
    _tool_cache: Optional[List[Any]] = None  # discover_all() 全量结果
    _filtered_tools: Optional[List[Any]] = (
        None  # get_tools_for_task() 筛选结果（首轮缓存）
    )

    # ── 执行状态（每轮变动）──
    iteration: int = 0
    interrupted: bool = False
    interrupted_reason: str = ""
    tool_results: List[Dict] = field(default_factory=list)
    # Layer 6a 循环检测修正 (2026-10-15): 该路径成功写入过至少一次 — 循环检测介入后
    # 反复读自己刚写/探查拦截过的文件不构成"死循环", 5 次阈值降级为强制作结。
    _written_file_paths: set = field(default_factory=set)
    # P3 (2026-10-20): 已执行工具事实摘要 (工具/关键参数/成败/体量/全文存档路径)。
    # 每轮注入 system, 与上下文压缩解耦 — 治"旧工具结果被压缩/截断后重跑同一命令"。
    _done_tools: List[Dict] = field(default_factory=list)
    # 2026-12-17 checkpoint-truth: 客观事实账本内存镜像 (fact_ledger.touch 每步刷,
    # write 每轮落盘)。完成门/便签投影读它, 不读 agent 自述。
    _fact_ledger: Dict = field(default_factory=dict)
    last_error: Optional[str] = None
    exit_reason: str = (
        ""  # 精确退出原因: plan_completed | empty_run_12_rounds | llm_timeout | ...
    )
    warnings: List[str] = field(default_factory=list)
    final_answer: str = ""
    react_depth: int = 0
    consecutive_failures: Dict[str, int] = field(default_factory=dict)
    consecutive_idle_rounds: int = 0  # 连续空转轮次计数
    _failed_code_hashes: Dict[str, int] = field(
        default_factory=dict
    )  # code_hash → fail count

    # ── 计划（plan-then-execute）──
    plan: List[PlanStep] = field(default_factory=list)
    plan_generation: int = 0  # 计划版本号，每次 re-plan 递增
    _step_retries: Dict[int, int] = field(default_factory=dict)

    # ── 工具调用上下文（由 on_wrap_tool_call 设置）──
    _current_tool_name: str = ""
    _current_tool_arguments: Dict = field(default_factory=dict)

    # ── 中间件数据 ──
    confidence_total: float = 0.0
    confidence_scores: List[float] = field(default_factory=list)
    reflection_history: List[Dict] = field(default_factory=list)

    # ── 并发控制 ──
    max_concurrent_tools: int = 5

    # ── 知识上下文（KEPA 注入，独立于 task_description）──
    knowledge_context: str = ""

    # ── 强制指令（独立于 task_description，不污染原始任务）──
    forced_instructions: str = ""
    # P0-2B: 独立任务锚点（= task_description 原文），每轮 system 复注，压缩后目标不丢
    _goal_anchor: str = ""
    # 标记当前是否处于审查/质量改进阶段，防止写入步骤被阻塞
    review_pending: bool = False

    # ── 上下文预算管理（ContextBudgetManager，可选）──
    context_budget: Optional[Any] = None

    # ── P1 方案3: 当前活跃 todo 清单(write_todos 工具维护), 压缩时传给 L4 正交注入 ──
    active_todos: List[Dict] = field(default_factory=list)

    # ── 对话历史累积（LLM 在后续轮次能看到之前的工具结果）──
    _conversation_history: List[Dict] = field(default_factory=list)

    # 子代理标记（由 spawn.py 设置，用于区分主/子代理）
    _is_subagent: bool = False

    # ── 记忆注入缓存（避免同 session 内重复查询 coordinator）──
    # 记录上次注入记忆时的 tool_results 长度，只有当有新工具结果时才重新注入
    _memory_injected_at_tool_count: int = 0

    # MiddlewareChain 引用（由 run_react 设置）
    _chain: Optional[Any] = None
    _pending_messages: Optional[List[Dict]] = None
    _last_reply: Any = None

    # ── 延迟观察队列（跨方法通道, 2026-11-29 ARC 重测修 NameError 强停）──
    # on_llm_invoke P1 丢弃反馈排入此列; on_tool_invoke 开头排空合并进本地
    # 队列, 与工具执行段追加一起, 在整批 tool 消息之后入 _conversation_history。
    _deferred_tool_messages: Optional[List[Dict]] = None

    # ── 2026-12-03 Phase0: 开工前冻结的任务规格（spec 一等公民）──
    # 与 active_todos（agent 自写自改）严格分开: spec_snapshot 来自用户原始
    # 任务文本, run_react 入口冻结后不再改, 供 QC 逐条对账 / 裁剪检测引用。
    # 结构: {"raw": 原任务文本, "items": [显式功能点 token...]}
    spec_snapshot: Optional[Dict] = None

    # ── 2026-12-05 P3: spec 门同 token 连续 N 轮 FAIL 降级放行 ──
    # 由 tool_registry._handle_update_goal 维护：_spec_rejects_by_token 记录各
    # 缺项 token 的连续驳回轮数，达到 XIAOLEI_SPEC_REJECT_STREAK_MAX 时该 token
    # 降级为警告放行；_spec_unverified 标记本轮有缺项被降级放行，不作完成凭证。
    _spec_rejects_by_token: Dict[str, int] = field(default_factory=dict)
    _spec_unverified: bool = False


@dataclass
class HookResult:
    """中间件钩子返回值 — 控制执行流程

    jump_to:
      "continue" — 正常继续
      "end"     — 终止执行
      "retry"   — 重试当前轮
    """

    jump_to: Literal["continue", "end", "retry"] = "continue"
    reason: str = ""


class BaseMiddleware:
    """中间件基类 — 所有中间件继承此类

    HOOKS: 声明此中间件使用的钩子列表
           - () 或 None: 所有钩子都触发
           - ("on_start", "on_tool_end"): 只触发这些钩子
    """

    HOOKS: tuple = ()

    def __init__(self):
        self._agent: Any = None

    def reset_task_state(self):
        """任务开始时重置中间件状态（子类可覆写）"""
        pass

    @property
    def agent(self):
        return self._agent

    @agent.setter
    def agent(self, value):
        self._agent = value

    async def on_start(self, ctx: RunContext) -> Optional[HookResult]:
        """执行开始"""
        pass

    async def on_llm_invoke(self, ctx: RunContext) -> Optional[HookResult]:
        """LLM 思考前"""
        pass

    async def on_tool_invoke(self, ctx: RunContext) -> Optional[HookResult]:
        """LLM 思考后"""
        pass

    async def on_plan_check(self, ctx: RunContext) -> Optional[HookResult]:
        """LLM 回复解析后、工具执行前 — 检查是否应执行计划中的工具调用"""
        pass

    async def on_tool_end(self, ctx: RunContext) -> Optional[HookResult]:
        """工具调用结束后"""
        pass

    async def on_wrap_tool_call(self, ctx: RunContext, next_mw: Callable) -> Any:
        """包裹工具调用（洋葱模式）"""
        return await next_mw()

    async def on_finish(self, ctx: RunContext) -> Optional[HookResult]:
        """执行完成"""
        pass

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}()"


class MiddlewareChain:
    """中间件链 — 按顺序执行所有中间件的各阶段钩子"""

    def __init__(self):
        self._middlewares: List[BaseMiddleware] = []
        # 2026-11-05 (批 4 修⑨): chain 自身也要留一份 agent 引用。
        # 旧实现只在 bind_agent 里逐个挂 mw._agent, chain 上**从来没有** `_agent`
        # → react_core._touch_agent_activity 的 `ctx._chain._agent` 恒 None
        # → agent.last_activity_ref 永不刷新 → min_progress 退化成「起跑 120s 定时杀」
        # (run 1793803589: 4 个节点 22:37:18 同时起跑, 22:39:18 同时被杀)。
        self._agent: Any = None

    def add(self, middleware: BaseMiddleware) -> "MiddlewareChain":
        self._middlewares.append(middleware)
        return self

    def remove(self, middleware_class: type) -> None:
        self._middlewares = [
            m for m in self._middlewares if not isinstance(m, middleware_class)
        ]

    def get(self, middleware_class: type) -> Optional[BaseMiddleware]:
        for m in self._middlewares:
            if isinstance(m, middleware_class):
                return m
        return None

    def bind_agent(self, agent: Any) -> None:
        # 2026-11-05 (批 4 修⑨): chain 层同步留一份 —— 活动戳/写盘戳的解析走
        # `ctx._chain._agent`, 只挂 middleware 的话那条路永远取不到 agent。
        self._agent = agent
        for mw in self._middlewares:
            mw._agent = agent

    async def on_start(self, ctx: RunContext) -> HookResult:
        # 任务开始时重置中间件状态
        for mw in self._middlewares:
            try:
                mw.reset_task_state()
            except Exception as e:
                logger.warning(f"Middleware {mw} reset_task_state error: {e}")

        for mw in self._middlewares:
            if mw.HOOKS and "on_start" not in mw.HOOKS:
                continue
            try:
                hr = await mw.on_start(ctx)
                if hr and hr.jump_to != "continue":
                    return hr
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"Middleware {mw} on_start error: {e}")
                mw_name = type(mw).__name__
                if "ReActCore" in mw_name or "Core" in mw_name:
                    ctx.interrupted = True
                    ctx.last_error = f"核心 middleware 异常: {e}"
                    return HookResult(jump_to="end")
        return HookResult()

    async def on_llm_invoke(self, ctx: RunContext) -> HookResult:
        for mw in self._middlewares:
            if mw.HOOKS and "on_llm_invoke" not in mw.HOOKS:
                continue
            try:
                hr = await mw.on_llm_invoke(ctx)
                if hr and hr.jump_to != "continue":
                    return hr
            except Exception as e:
                # 2026-10-21: 带 traceback — 旧实现只打异常文本, 于是
                # "[Errno 2] No such file or directory" 这种不带路径的 OSError
                # 完全没法定位 (e2e3 里 4 个子代理 0.0s 全灭就卡在这)。
                logger.warning(
                    f"Middleware {mw} on_llm_invoke error: {e}", exc_info=True
                )
                # 核心 middleware 失败时中断执行，避免静默空转
                mw_name = type(mw).__name__
                if "ReActCore" in mw_name or "Core" in mw_name:
                    ctx.interrupted = True
                    ctx.last_error = f"核心 middleware 异常: {e}"
                    return HookResult(jump_to="end")
        return HookResult()

    async def on_tool_invoke(self, ctx: RunContext) -> HookResult:
        for mw in self._middlewares:
            if mw.HOOKS and "on_tool_invoke" not in mw.HOOKS:
                continue
            try:
                hr = await mw.on_tool_invoke(ctx)
                if hr and hr.jump_to != "continue":
                    return hr
            except Exception as e:
                logger.warning(f"Middleware {mw} on_tool_invoke error: {e}")
        return HookResult()

    async def on_plan_check(self, ctx: RunContext) -> HookResult:
        """LLM 回复解析后、工具执行前调用"""
        for mw in self._middlewares:
            if mw.HOOKS and "on_plan_check" not in mw.HOOKS:
                continue
            try:
                hr = await mw.on_plan_check(ctx)
                if hr and hr.jump_to != "continue":
                    return hr
            except Exception as e:
                logger.warning(f"[{type(mw).__name__}] on_plan_check 异常: {e}")
        return HookResult()

    async def on_tool_end(self, ctx: RunContext) -> HookResult:
        for mw in self._middlewares:
            if mw.HOOKS and "on_tool_end" not in mw.HOOKS:
                continue
            try:
                hr = await mw.on_tool_end(ctx)
                if hr and hr.jump_to != "continue":
                    return hr
            except Exception as e:
                logger.warning(f"Middleware {mw} on_tool_end error: {e}")
        return HookResult()

    async def on_finish(self, ctx: RunContext) -> HookResult:
        for mw in self._middlewares:
            if mw.HOOKS and "on_finish" not in mw.HOOKS:
                continue
            try:
                hr = await mw.on_finish(ctx)
                if hr and hr.jump_to != "continue":
                    return hr
            except Exception as e:
                logger.warning(f"Middleware {mw} on_finish error: {e}")
        return HookResult()

    async def on_wrap_tool_call(self, ctx: RunContext, tool_args: Dict) -> Dict:
        # 设置工具调用信息到 ctx，供 PermissionMiddleware 等中间件使用
        ctx._current_tool_name = tool_args.get("name", "")
        # arguments 可能是 JSON 字符串，需要解析
        raw_args = tool_args.get("arguments", {})
        if isinstance(raw_args, str):
            raw_args = safe_parse_json(raw_args)
        ctx._current_tool_arguments = raw_args

        async def _run_chain(index: int) -> Dict:
            if index >= len(self._middlewares):
                from core.multi_agent_v2.agents.tool_cache import get_tool_cache
                from core.multi_agent_v2.tools.tool_registry import get_tool_registry

                registry = get_tool_registry()
                cache = get_tool_cache()
                name = tool_args.get("name", "")
                args = raw_args

                # 缓存检查
                cached = await cache.get(name, args)
                if cached is not None:
                    return dict(cached)

                handler = registry.get_handler(name)
                if handler:
                    # 参数校验：执行前校验参数合法性
                    # 对标 Opencode 的 InvalidArgumentsError 回传机制：
                    # 校验失败 → 不执行 handler → forced_instructions 驱动 LLM 重试
                    valid, error_msg = registry.validate_arguments(name, args)
                    if not valid:
                        logger.warning(f"参数校验失败: {name} - {error_msg[:200]}")
                        ctx.forced_instructions = (
                            f"⚠️ 【参数错误】上一轮工具调用 '{name}' 的参数不正确，必须修正后重试：\n"
                            f"{error_msg}\n\n"
                            f"请根据正确的参数 Schema 重新调用 {name}，不要输出文本答案，不要执行其他无关操作。"
                        )
                        return {
                            "success": False,
                            "error": error_msg,
                            "result": {"error": error_msg},
                            "tool_call": tool_args,
                            "_validation_error": True,  # 标记校验错误，on_tool_invoke 据此跳过历史记录
                        }
                    try:
                        # ponytail: 需要 ctx 的 handler（如 write_todos 同步计划）按签名传 ctx
                        # 修复 #018: inspect.signature 每次调用都很贵，加 LRU 缓存
                        import functools
                        import inspect as _inspect

                        @functools.lru_cache(maxsize=256)
                        def _signature_accepts_ctx(handler_id, handler_ref):
                            try:
                                return (
                                    "ctx" in _inspect.signature(handler_ref).parameters
                                )
                            except (ValueError, TypeError):
                                return False

                        # 用 id(handler) 当 cache key — handler 不可哈希
                        _accepts_ctx = _signature_accepts_ctx(id(handler), handler)
                        if _accepts_ctx:
                            result = await handler(args, ctx=ctx)
                        else:
                            result = await handler(args)
                        # 注册表层统一输出截断（对标 opencode boundOutput）
                        # 2026-11-26: 携带命令文本 → execute_shell/execute_python
                        # 走动态输出限额（长上下文命令给足 50000，一次看全，
                        # 不再"中段被剪 → 换写法重跑"）。
                        from core.multi_agent_v2.tools.tool_result import (
                            bound_result,
                            extract_command,
                        )

                        result = bound_result(name, result, extract_command(args))
                        # 统一 ok/err 协议：兼容新旧格式
                        from core.multi_agent_v2.tools.tool_result import (
                            extract_error,
                            is_ok,
                        )

                        if not is_ok(result):
                            return {
                                "success": False,
                                "error": extract_error(result) or "工具执行失败",
                                "result": result,
                                "tool_call": tool_args,
                            }
                        response = {
                            "success": True,
                            "result": result,
                            "tool_call": tool_args,
                        }
                        await cache.set(name, args, response)
                        return response
                    except Exception as e:
                        return {
                            "success": False,
                            "error": str(e),
                            "tool_call": tool_args,
                        }
                return {
                    "success": False,
                    "error": f"no handler for {name}",
                    "tool_call": tool_args,
                }
            mw = self._middlewares[index]
            return await mw.on_wrap_tool_call(ctx, lambda: _run_chain(index + 1))

        return await _run_chain(0)

    def __len__(self) -> int:
        return len(self._middlewares)

    def __repr__(self) -> str:
        return f"MiddlewareChain({len(self._middlewares)} middlewares)"




# ════════════════════════════════════════════════════════════════
# 2026-12-03 Phase1: 结构化判词（一句话 FAIL → 可用回执）
# ════════════════════════════════════════════════════════════════

QC_ROOT_CAUSES = ("缺功能", "未验证", "引用不实", "答非所问", "裁剪需求", "其它")

# 结构化判词格式（spec 门启用时要求 LLM 按此一行输出）:
#   FAIL | 根因=<类别> | 规格=<第N条/token> | 修复=<一句话> | 理由=<一句话>
_QC_FIELD_RE = re.compile(r"(根因|规格|修复|理由)\s*[:=]\s*([^|]+)")
_QC_RATIONALIZATION_RE = re.compile(
    r"先(?:出|做)?基础版|以后再?迭代|留待后续|最小核心|暂不实现"
)


def parse_qc_verdict(feedback: str) -> Dict[str, str]:
    """把 QC 判词解析成结构化回执（纯函数，兼容旧的一句话 FAIL）。

    返回 {summary, root_cause_category, violated_spec_item, evidence, required_fix}。
    - 结构化格式 `FAIL | 根因=.. | 规格=.. | 修复=.. | 理由=..` → 逐字段取；
    - 旧格式 `FAIL: 一句话理由` → 推断根因类别（关键词启发式），字段尽量填；
    - 空串（PASS）→ 全空。
    判词是 LLM 自由文本，解析不出也不抛（宁可 category=其它）。
    """
    raw = str(feedback or "").strip()
    out = {
        "summary": "", "root_cause_category": "", "violated_spec_item": "",
        "evidence": "", "required_fix": "",
    }
    if not raw:
        return out
    fields = {}
    for m in _QC_FIELD_RE.finditer(raw):
        fields[m.group(1)] = m.group(2).strip()
    summary = fields.get("理由") or raw.split("|", 1)[-1].strip().lstrip(":：").strip()
    out["summary"] = summary[:200]
    out["root_cause_category"] = fields.get("根因", "")[:30]
    out["violated_spec_item"] = fields.get("规格", "")[:80]
    out["required_fix"] = fields.get("修复", "")[:120]
    out["evidence"] = fields.get("理由", "")[:120] if fields.get("理由") else ""
    # 启发式推断根因（结构化没给时）
    if not out["root_cause_category"]:
        text = raw.lower()
        if _QC_RATIONALIZATION_RE.search(raw):
            cat = "裁剪需求"
        elif any(k in text for k in ("未验证", "没跑", "没测", "声称通过", "没有事实")):
            cat = "未验证"
        elif any(k in text for k in ("引用", "幻觉", "事实", "编号")):
            cat = "引用不实"
        elif any(k in text for k in ("答非所问", "无关", "跑题", "偏离")):
            cat = "答非所问"
        elif any(k in text for k in ("缺失", "未实现", "没有实现", "未落地", "没做")):
            cat = "缺功能"
        else:
            cat = "其它"
        out["root_cause_category"] = cat
    return out


