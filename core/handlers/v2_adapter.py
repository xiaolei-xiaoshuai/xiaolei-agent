"""V2 适配层 — 用 System A (V2 run_react) 替代旧 System B handler 实现

此模块提供与旧 handlers 相同的接口，但内部使用 V2 ReActCore (System A)。
彻底移除 System B (SkillDispatcher, SkillRegistry, GuidanceSkill) 依赖。
"""

import logging
from typing import Dict, Any, Optional, List
import asyncio

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════
# System A 技能匹配替代品 (替代旧 _dispatcher.match_skill)
# ══════════════════════════════════════════════════════════════

# 简单关键词 -> 技能名映射 (System A: 用 discover_skills() 发现的 skill 名)
# 旧 System B 用 SkillDispatcher.keyword_trie 做匹配，这里用简单规则替代
_SKILL_KEYWORDS: Dict[str, List[str]] = {
    "chat": ["聊天", "闲聊", "你好", "hi", "hello"],
    "deep_thinking": ["深度思考", "深度分析", "复杂推理", "think"],
    "multi_step": ["多步", "分步", "先.*然后", "第一步.*第二步"],
    "advanced_automation": ["自动化", "工作流", "workflow", "自动"],
    "rag_search": ["搜索", "查找", "rag", "知识库"],
    "text_analyzer": ["分析文本", "文本分析", "analyze text"],
    "batch_operations": ["批量", "批处理", "batch"],
    "system_toolbox": ["时间", "日期", "几点", "几号"],
    "mcp_suggestion": ["mcp", "推荐", "建议"],
    "third_party_": ["第三方", "third party"],
}


def match_skill(message: str) -> str:
    """System A 替代旧 _dispatcher.match_skill() — 简单关键词匹配。

    旧 System B: SkillDispatcher.keyword_trie + priority
    System A: 简单关键词规则；真正的技能选择由 LLM 通过 <available_skills> + skill 工具完成。
    此函数仅作为 API 兼容层，真实技能选择在 V2 ReAct 循环中由 LLM 决定。
    """
    msg_lower = message.lower()
    for skill_name, keywords in _SKILL_KEYWORDS.items():
        for kw in keywords:
            if kw in msg_lower:
                return skill_name
    return "chat"  # 默认闲聊


# ══════════════════════════════════════════════════════════════
# System A 技能发现 (替代旧 _dispatcher.skill_details)
# ══════════════════════════════════════════════════════════════

async def get_available_skills() -> Dict[str, Any]:
    """获取可用技能列表 (System A: discover_skills)"""
    try:
        from core.multi_agent_v2.skills.skill_loader import discover_skills
        return discover_skills()
    except Exception as e:
        logger.warning(f"discover_skills 失败: {e}")
        return {}


# ══════════════════════════════════════════════════════════════
# V2 适配：handle_single_step / handle_multi_step 替代实现
# ══════════════════════════════════════════════════════════════

async def handle_single_step(
    message: str,
    user_id: int,
    skill_name: str,
    agent_id: str,
    dispatcher: Any = None,  # 保留参数兼容性，不再使用
    db_initialized: bool = False,
) -> Dict[str, Any]:
    """V2 替代旧 handle_single_step — 统一走 run_react。

    旧逻辑: dispatcher.extract_params -> SkillRegistry.get(skill).execute()
    System A: run_react 让 LLM 读 <available_skills>、调 skill 工具、自主决定工具调用。
    """
    try:
        from core.multi_agent_v2.agents.react_core import run_react_guarded
    except ImportError as e:
        logger.error(f"V2 run_react 导入失败: {e}")
        return {"success": False, "reply": f"V2 核心不可用: {e}", "tool_call": {"name": skill_name, "params": {}}}

    # skill_name 作为任务提示词的提示，但真正的技能选择由 LLM 通过 skill 工具决定
    task_desc = f"[技能提示: {skill_name}] {message}" if skill_name != "chat" else message

    try:
        result = await run_react_guarded(
            task_description=task_desc,
            model="",
            personality_prompt="",
            is_subagent=False,
            use_plan=False,
            user_id=str(user_id),
        )
        return {
            "success": result.get("success", True),
            "reply": result.get("final_answer", "") or result.get("reply", "处理完成"),
            "tool_call": result.get("tool_call"),
            "result": result.get("result"),
        }
    except Exception as e:
        logger.error(f"V2 run_react 执行失败: {e}")
        return {"success": False, "reply": f"执行失败: {e}", "tool_call": {"name": skill_name, "params": {}}}


async def handle_multi_step(message: str, user_id: int) -> Dict[str, Any]:
    """V2 替代旧 handle_multi_step — 统一走 run_react (use_plan=True 可选)"""
    try:
        from core.multi_agent_v2.agents.react_core import run_react_guarded
    except ImportError as e:
        logger.error(f"V2 run_react 导入失败: {e}")
        return {"success": False, "reply": f"V2 核心不可用: {e}"}

    try:
        result = await run_react_guarded(
            task_description=message,
            model="",
            personality_prompt="",
            is_subagent=False,
            use_plan=False,  # 2026-10-26: 多步任务也不预制定步骤 (小雷版全临时决定, 对齐 OpenCode 无 plan); plan 那层彻底关
            user_id=str(user_id),
        )
        return {
            "success": result.get("success", True),
            "reply": result.get("final_answer", "") or result.get("reply", "处理完成"),
            "tool_call": result.get("tool_call"),
            "result": result.get("result"),
        }
    except Exception as e:
        logger.error(f"V2 run_react 多步执行失败: {e}")
        return {"success": False, "reply": f"执行失败: {e}"}


async def handle_multi_step_streaming(
    message: str,
    user_id: int,
    websocket: Any,
) -> Dict[str, Any]:
    """WebSocket 流式多步任务 — 简化版，复用 handle_multi_step"""
    # 简化实现：先跑完整任务，再通过 websocket 分批发送结果
    # 完整的流式需要更复杂的实现，这里先用非流式兜底
    result = await handle_multi_step(message, user_id)
    return result


async def handle_chat(
    message: str,
    user_id: int,
    agent_id: str,
    db_initialized: bool = False,
) -> Dict[str, Any]:
    """V2 替代旧 handle_chat — 统一走 run_react (聊天模式)"""
    return await handle_single_step(message, user_id, "chat", "default", None, db_initialized)


# ══════════════════════════════════════════════════════════════
# System A 派发器替代品 (替代旧 _dispatcher 全局)
# ══════════════════════════════════════════════════════════════

class _SystemADispatcherShim:
    """旧 _dispatcher 的 System A 替代品 — 仅提供 API 兼容所需的方法"""

    def match_skill(self, message: str) -> str:
        return match_skill(message)

    @property
    def skill_details(self) -> Dict[str, Any]:
        # 同步调用异步函数的简化版，实际使用时建议改用异步 get_available_skills()
        try:
            import asyncio
            return asyncio.run(get_available_skills())
        except Exception:
            return {}

    def reload_config(self) -> None:
        """System A 无中央配置，无需重载"""
        pass


# 全局实例 (替代旧 _dispatcher 全局变量)
_dispatcher_shim = _SystemADispatcherShim()


def get_dispatcher() -> _SystemADispatcherShim:
    """替代旧 get_dispatcher()"""
    return _dispatcher_shim


# 兼容旧代码的全局变量名
_dispatcher = _dispatcher_shim


# ══════════════════════════════════════════════════════════════
# 其它旧 handlers 需要的兼容函数
# ══════════════════════════════════════════════════════════════

async def handle_automation_workflow(message: str, user_id: int) -> Dict[str, Any]:
    """保留原 workflow_handler 实现 (不依赖 System B)"""
    try:
        from core.workflow.automation_workflow import get_workflow_engine
        engine = get_workflow_engine()
    except ImportError as e:
        logger.error(f"导入工作流引擎失败: {e}")
        return {"reply": f"工作流引擎未加载: {e}", "success": False}

    workflow_result = await engine.create_smart_workflow(message)
    if not workflow_result.get("success"):
        return {"reply": "无法识别工作流意图", "success": False}

    result = await engine.execute_workflow(workflow_result["workflow"], generate_report=True)

    from pathlib import Path
    reply_lines: List[str] = [f"工作流 [{result['workflow_name']}] 执行完成"]
    reply_lines.append(f"总耗时: {result['total_time']}s")

    for r in result.get("results", []):
        step: int = r.get("step", 0)
        success: bool = r.get("success", False)
        status_icon: str = "[OK]" if success else "[FAIL]"
        step_type: str = r.get("type", "")

        if step_type == "scrape":
            reply_lines.append(
                f"  {status_icon} 步骤{step}: 爬取{r.get('site', '')}"
                f" - {r.get('data', {}).get('count', 0)}条"
            )
        elif step_type == "analyze":
            reply_lines.append(f"  {status_icon} 步骤{step}: 数据分析完成")
        elif step_type == "automate":
            reply_lines.append(f"  {status_icon} 步骤{step}: {r.get('action', '')}")
        else:
            reply_lines.append(f"  {status_icon} 步骤{step}: {step_type}")

    if result.get("report_path"):
        report_name = Path(result["report_path"]).name
        reply_lines.append(f"\n报告已保存到桌面: {report_name}")

    return {"reply": "\n".join(reply_lines), "success": result.get("success", False)}


def get_dispatcher() -> _SystemADispatcherShim:
    """兼容旧 get_dispatcher()"""
    return _dispatcher_shim


# 兼容旧全局变量引用
_dispatcher = _dispatcher_shim
_processor = None
_planner = None
_db_initialized = False

def set_global_refs(dispatcher: Any, processor: Any, planner: Any, db_initialized: bool) -> None:
    """兼容旧 set_global_refs"""
    global _processor, _planner, _db_initialized
    _processor = processor
    _planner = planner
    _db_initialized = db_initialized

def get_processor(): return _processor
def get_planner(): return _planner
def is_db_initialized(): return _db_initialized

# 兼容旧 _check_global_refs
def _check_global_refs():
    pass  # System A 无需检查 dispatcher

# 兼容旧 short_term_memory / context 相关
short_term_memory = {}
bfs_processor = None

def add_to_context_memory(*args, **kwargs): pass
def get_context_for_llm(*args, **kwargs): return ""
def search_context_by_keywords(*args, **kwargs): return []

# 兼容旧持久化函数
async def save_chat_history(*args, **kwargs): pass
async def save_task_log(*args, **kwargs): pass
def get_system_prompt(*args, **kwargs): return ""

# 兼容旧 code_fallback
async def try_code_generation(*args, **kwargs): 
    return {"success": False, "reply": "代码降级未实现"}

def convert_action_to_natural_language(*args, **kwargs): return ""
async def process_task_with_processor(*args, **kwargs): return {}