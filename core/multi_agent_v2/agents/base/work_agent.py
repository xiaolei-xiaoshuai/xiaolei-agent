"""
WorkAgent - 统一智能体（精简版）

单一 Agent 类型，统一走 _execute_fast 快路径（ReAct 直通）。

核心保留：
  - personality/role → system_prompt_for_role() → 注入 LLM
  - temp_memory 临时记忆
  - _execute_fast() → run_react() → 4层 MiddlewareChain
  - 任务完成即消失（finally 清理）

已删除：
  - adapt_to_task() / capabilities 系统（不参与实际执行决策）
  - _execute_full 路径（已删除）
  - light_mode 参数
  - SharedBus 总线监听（JS Workflow 独立模式，agent 间不通信）
"""

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional

from .base_agent import BaseAgent
from .models import ActionResult, AgentType, Task

logger = logging.getLogger(__name__)


async def shared_bus_queryable_hint(desc: str, bus: Any, exclude_source: str = "") -> str:
    """B6 (2026-11-05, spec T6): SharedBus 工作记忆 → **可查询入口**（不塞有损转述）。

    按 desc 词切扫描 SharedBus 知识库命中项 → 返回注入块文本。每条目给
    「来源 agent + 知识键 + query_peers 指针」, 下游节点**对等直连自取全量**
    （操作账本 / 知识库 get_knowledge）, 主 agent 不再替下游中继/转述上游成果
    —— 旧的「meta.summary[:200] 截断文本塞进 task.description」链路即
    有损转述中继, B6 废止（spec T6「保留可查询入口而非塞截断文本」）。

    注入块前缀保留 ``📋 其他 Agent 已有成果:`` —— completion_contract 的
    ``_SHARED_BUS_BLOCK_RE`` 按该前缀到文末剥离（防上游成果冒充本节点任务要求）,
    改前缀必同步改正则。

    无命中 / 异常 → 空串（调用方不注入, 原链路零影响）。
    """
    try:
        lines: List[str] = []
        for _w in re.findall(r'[一-鿟\w]{2,}', desc)[:5]:
            _results = await bus.search_knowledge(_w)
            if not _results:
                continue
            for _k, _v in _results.items():
                _meta = (_v or {}).get("meta", {}) or {}
                _src = str(_meta.get("source") or "")
                # 2026-11-08: 自引用过滤 — 本 agent 自己存的知识(analysis:xxx / kepa:xxx)
                # 不是"其他 Agent 的成果"。无来源或来源 = exclude_source 的条目全部跳过,
                # 避免把本会话自身成果以"其他 Agent"口吻串进提示(2026-11-08 orca 现场根因③)。
                if not _src or (exclude_source and _src == exclude_source):
                    continue
                _parts = []
                if _src:
                    _parts.append(f"来源 {_src}")
                _parts.append(f"知识键 '{_k}'")
                _pointer = (
                    f"query_peers(agent_id='{_src}') 查操作账本; " if _src else ""
                )
                _parts.append(
                    _pointer + f"SharedBus 知识库键 '{_k}' 自取全量 — "
                    "对等直连, 不经主 agent 中转述"
                )
                lines.append("  └─ " + " · ".join(_parts))
            if lines:
                break  # 与旧实现同口径: 首个命中词即注入, 不刷屏
        if not lines:
            return ""
        return (
            "\n\n📋 其他 Agent 已有成果: 以下仅给可查询入口（非有损转述）, "
            "详情自取:\n" + "\n".join(lines[:8])
        )
    except Exception:
        return ""


class WorkAgent(BaseAgent):
    """统一工作 Agent — 根据任务动态调整行为和能力"""

    def __init__(
        self,
        agent_id: Optional[str] = None,
        name: Optional[str] = None,
        description: str = "通用工作 Agent，根据任务动态调整",
        personality: str = "",
        role: str = "",
    ):
        super().__init__(
            agent_id=agent_id,
            agent_type=AgentType.WORKER,
            name=name,
            description=description,
            personality=personality,
            role=role,
        )

        # 模型覆盖（orchestrator 动态设置）
        self._model_override: str = ""

        # 工作记录
        self.work_history: List[Dict[str, Any]] = []

        # Agent标签，用于输出前缀
        self._agent_label: str = name or "Agent"

        # 已注入文件路径缓存（项目分析用，拦截重复 read_file）
        self._cached_file_paths: set = set()

        # stallMs 看门狗：「最近一次产出（工具调用 / LLM 回复）」的时刻戳。
        # execute() 起跑时置为 time.monotonic()，run_react 每次刷 ctx._last_activity_ts
        # 时同步刷本 ref（见 react_core 的 _touch_activity）。外层 orchestrator 轮询
        # 读 agent.last_activity_ref[0] 判断 agent 是否还在持续产出（stall 看门狗语义，
        # 对齐 Claude Code stallMs：输出空闲才判挂死，而不是执行总时长）。
        self.last_activity_ref: Optional[List[float]] = None

        # min_progress 产出判据（2026-11-05，批 4 修⑩）：「最近一次真写盘」的时刻戳。
        # 语义与 last_activity_ref 相反 —— execute() 起跑置 [0.0]（0 = 还没写过），
        # 只有 write_file / edit_file 成功才刷新（react_core._touch_agent_write）。
        # 外层 orchestrator 读它判断「必需文件类任务在 T 秒内有没有真的放下文件」，
        # 而不是只看「有没有动静」（读文件也算动静）。
        self.last_write_ref: Optional[List[float]] = None

        logger.info(f"WorkAgent 初始化完成: {self.agent_id}")

    def touch_activity(self) -> None:
        """刷「最近产出」活动戳（stallMs 看门狗用，对齐 Claude Code stallMs 语义）。

        run_react 每次工具调用成功 / LLM 成功回复时调用。没有 ref（execute 没起跑
        或非编排场景）则 no-op。线程安全：单元素 list 的赋值是原子的（CPython GIL）。
        """
        if self.last_activity_ref is not None:
            self.last_activity_ref[0] = time.monotonic()

    def touch_write(self) -> None:
        """刷「最近一次真写盘」戳（min_progress 早判用，2026-11-05 批 4 修⑩）。

        run_react 只在 write_file / edit_file 成功时调用。没有 ref 则 no-op。
        """
        if self.last_write_ref is not None:
            self.last_write_ref[0] = time.monotonic()

    def reset(self) -> None:
        """重置 Agent 状态，为下次复用做准备"""
        self.work_history = []
        self._model_override = ""
        self._cached_file_paths = set()
        self.last_activity_ref = None
        self.last_write_ref = None
        try:
            from core.multi_agent_v2.tools.cache import clear_project_file_cache
            # P1 修复: 只清当前 Agent 的 session 桶，不清全局
            _sid = getattr(self, 'agent_id', '') or ''
            clear_project_file_cache(session_id=_sid)
        except Exception:
            pass
        self.reset_temp_memory()
        self.personality = ""
        self.role = ""
        logger.debug(f"WorkAgent {self.agent_id} 状态已重置")

    # ── 执行入口 ───────────────────────────────────────────────────────

    async def execute(self, task: Task) -> ActionResult:
        """执行任务 - 统一执行入口（无全局超时，由内部逻辑控制）"""
        # stallMs 看门狗：起跑时初始化「最近产出」活动戳 ref（time.monotonic）。
        # 外层 orchestrator 轮询读 self.last_activity_ref[0] 判断 agent 是否还在干活；
        # run_react 每次刷 ctx._last_activity_ts 时调用 self.touch_activity() 同步刷它。
        # finally 里置 None（防池复用串台 + 防 ref 泄漏）。
        self.last_activity_ref = [time.monotonic()]
        # min_progress 产出判据（2026-11-05，批 4 修⑩）：起跑置 0 = 「还没写过」，
        # 与活动戳相反（活动从起跑就存在，写盘必须真发生）。
        self.last_write_ref = [0.0]
        try:
            return await self._execute_fast(task)
        finally:
            self.last_activity_ref = None
            self.last_write_ref = None

    async def _execute_fast(self, task: Task) -> ActionResult:
        """轻量执行 — 直通 ReAct 快路径"""
        logger.info(f"WorkAgent [轻量] 执行任务: {task.task_id} ({task.type})")
        start = time.time()
        desc = task.description

        # 2026-10-17 缺陷3: 低意图门槛 — 纯问候/确认直接确定性 ACK, 不放行
        # SharedBus 前置 + ReAct 10 轮工具循环 + 工作主题记忆注入 ("你好"日志
        # 答非所问根因)。放在 bus/guidance 注入之前, 门槛命中则整条链路零成本。
        try:
            from core.multi_agent_v2.agents.low_intent import is_low_intent_input, low_intent_reply
            if is_low_intent_input(desc):
                logger.info(f"低意图输入门槛: '{str(desc)[:30]}' 直接回 ACK, 跳过 ReAct")
                return ActionResult(
                    success=True,
                    output=low_intent_reply(desc),
                    execution_time=time.time() - start,
                    metadata={"light_mode": True, "iterations": 0, "low_intent_ack": True},
                )
        except Exception:
            pass

        try:
            # ── SharedBus 工作记忆: B6 可查询入口（不塞有损转述, 下游对等直连）──
            try:
                from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus
                _bus = get_shared_bus()
                _found = False
                _hint = await shared_bus_queryable_hint(
                    desc, _bus,
                    # 本 agent 自己存的分析成果不算"其他 Agent 的成果"
                    exclude_source=str(getattr(self, "agent_id", "") or ""),
                )
                if _hint:
                    desc = f"{desc}{_hint}"
                    task.description = desc
                    _found = True
                    _n_hint = _hint.count("  └─ ")
                    print(f"    \033[1;35m📋 工作记忆: {_n_hint} 条已有成果可查询入口已注入\033[0m")
                if not _found:
                    print(f"    \033[2;35m📋 工作记忆: 无已有成果\033[0m")
            except Exception:
                pass

            # ── 统一走 ReActCore 中间件链 ──
            _mr = task.context.get("max_rounds", 0)
            max_rounds = max(_mr, 10) if _mr else 10
            logger.info(f"WorkAgent → UnifiedAgent (max_rounds={max_rounds})")
            from core.multi_agent_v2.agents.unified_agent import run_unified

            # ── Guidance 注入 (System A: 通过 discover_skills 发现匹配的 skill)──
            guidance_text = ""
            try:
                from core.multi_agent_v2.skills.skill_loader import discover_skills
                _skills = discover_skills()
                # 简单关键词匹配找相关 skill
                _desc_lower = desc.lower()
                for _skill in _skills.values():
                    _kw = getattr(_skill, "description", "").lower()
                    if any(kw in _desc_lower for kw in _kw.split() if len(kw) > 2):
                        _guide = _skill
                        break
                if _guide:
                    guidance_text = _guide.content[:2000]
            except Exception as _e:
                logger.debug(f"Guidance 加载跳过: {_e}")

            # 如果有 Guidance，注入到 personality_prompt
            guidance_text = guidance_text
            pp = self.system_prompt_for_role()
            if guidance_text:
                pp += "\n\n<guidance>\n" + guidance_text[:2000] + "\n</guidance>"

            result = await run_unified(
                desc,
                max_rounds=max_rounds,
                model=task.context.get("model", ""),
                personality_prompt=pp,
                agent=self,
                allowed_tools=task.context.get("allowed_tools"),
                disallowed_tools=task.context.get("disallowed_tools"),
                tool_preference=set(),
                user_id=str(getattr(self, 'user_id', '')),
                session_id=str(getattr(self, 'agent_id', '')),  # 修复(B): 复用 agent_id 作 session，跨任务历史不丢
                mode="react",
                # 规划模式 (2026-11-20): chat 入口经 task.context 传入 — 只写计划 + 只读探查,
                # 完成弹窗由 chat_handler 侧 (plan_gate) 消费; 缺省 False 走正常执行链路。
                plan_only_mode=bool(task.context.get("plan_only_mode", False)),
            )

            elapsed = time.time() - start
            success = result.get("success", False)
            output = result.get("answer", "")
            error = result.get("error", "")

            ar = ActionResult(
                success=success,
                output=str(output) if output else None,
                error=error,
                execution_time=elapsed,
                # P0#2 (2026-10-18): 透传 ReAct 的 exit_reason 到 ActionResult,
                # 打通 $dag 下游诊断链 (loop_check_force_stop 等不再被 success bool 吞掉)。
                exit_reason=str(result.get("exit_reason", "") or ""),
                metadata={
                    "light_mode": True,
                    "iterations": result.get("iterations", 0),
                    # 2026-10-26 答复可读性: 给人看的答复 (答复卡) + 事实快照。
                    # 缺失时 CLI 回退 output, 旧调用方零影响。
                    "answer_display": result.get("answer_display"),
                    "answer_card": result.get("answer_card"),
                    # 2026-10-07 P1+P2: 澄清选项透传给 CLI 单轮弹窗 (缺失/None 两种消费方都兼容)
                    "clarification_options": result.get("clarification_options"),
                    "clarification_question": result.get("clarification_question"),
                    # 2026-12-20: 弹窗进度核对块 (契约门/收尾兜底弹窗挂的
                    # ✅已完成/❌未完成/▶下一步 数据), CLI select_option 分支渲染。
                    "clarification_progress": result.get("clarification_progress"),
                    # 2026-11-11: 验证/契约门预算用尽挂弹窗标记 — CLI select_option
                    # 专用分支消费 (选「继续」→ 带修复指令续跑 1 次, 防死循环)
                    "verification_blocked": result.get("verification_blocked", False),
                    # 修② (2026-11-04, P0-2): 零产出禁放行证据键透传 — 编排层
                    # orchestrator._no_progress_gate 靠这两键判「必需文件 0 落盘 +
                    # 无验证器通过」。react_core 出口数据源异常时不挂键 → 这里
                    # 也不挂 → 门跳过 (宁漏勿误杀)。
                    # 2026-11-15 (P2): tool_timeouts 同批透传 —— 结局分级据此
                    # 区分「被 timeout 砍」与「任务本身失败」（重派给加大 timeout
                    # 的定向指令，不裸重派）。
                    **{k: result[k] for k in ("did_write_paths", "verification_pass",
                                              "tool_timeouts",
                                              "goal_continue", "goal_continue_task",
                                              "goal_continue_retries",
                                              "goal_continue_reason",
                                              "goal_continue_pending",
                                              "goal_continue_last_line")
                       if k in result},
                },
            )

            self.work_history.append(
                {
                    "task_id": task.task_id,
                    "task_type": task.type,
                    "success": success,
                    "execution_time": elapsed,
                    "timestamp": time.time(),
                }
            )
            if len(self.work_history) > 100:
                self.work_history = self.work_history[-100:]

            logger.info(f"WorkAgent [轻量] 完成: success={success} {elapsed:.1f}s")

            # ── SharedBus 工作记忆：写入分析成果 ──
            _answer = str(output)[:300] if output else ""
            if _answer and len(_answer) > 20 and success:
                try:
                    from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus
                    _bus = get_shared_bus()
                    _tags = set(re.findall(r'[一-鿟\w]{2,}', desc)[:5])
                    await _bus.store_knowledge(
                        key=f"analysis:{self.agent_id}",
                        data={"result": output, "task": desc[:200]},
                        tags=_tags,
                        source=self.agent_id,
                        summary=_answer[:200],
                    )
                except Exception:
                    pass

            return ar

        except Exception as e:
            logger.error(f"WorkAgent [轻量] 异常: {e}")
            return ActionResult(
                success=False, error=str(e), execution_time=time.time() - start
            )

    def get_work_stats(self) -> Dict[str, Any]:
        """获取工作统计"""
        if not self.work_history:
            return {"total_tasks": 0}
        total = len(self.work_history)
        successful = sum(1 for r in self.work_history if r.get("success"))
        by_type: Dict[str, int] = {}
        for r in self.work_history:
            t = r.get("task_type", "unknown")
            by_type[t] = by_type.get(t, 0) + 1
        return {
            "total_tasks": total,
            "successful": successful,
            "success_rate": successful / total if total > 0 else 0,
            "by_type": by_type,
        }
