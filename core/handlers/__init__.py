"""Handlers 统一入口 — V2 适配版 (System A only)

彻底移除 System B (SkillDispatcher, SkillRegistry, GuidanceSkill) 依赖。
所有 handler 实现改用 V2 run_react (System A)。
插件 skill 面通过 plugin.skill_loader.discover_skills 接入。
"""

# ══════════════════════════════════════════════════════════════
# V2 适配层导入 (替代旧 System B 实现)
# ══════════════════════════════════════════════════════════════

from .v2_adapter import (
    # 核心 handler 替代实现
    handle_single_step,
    handle_multi_step,
    handle_multi_step_streaming,
    handle_chat,
    handle_automation_workflow,
    
    # System A 派发器替代品 (替代旧 _dispatcher/SkillDispatcher)
    match_skill,
    get_available_skills,
    get_dispatcher,
    _dispatcher,
    _dispatcher_shim,
    
    # 全局引用兼容
    set_global_refs,
    get_dispatcher as get_dispatcher_fn,
    get_processor,
    get_planner,
    is_db_initialized,
    _check_global_refs,
    _dispatcher,
    _processor,
    _planner,
    _db_initialized,
    
    # Context/记忆兼容
    short_term_memory,
    bfs_processor,
    add_to_context_memory,
    get_context_for_llm,
    search_context_by_keywords,
    
    # 持久化兼容
    save_chat_history,
    save_task_log,
    get_system_prompt,
    
    # 工具兼容
    try_code_generation,
    convert_action_to_natural_language,
    process_task_with_processor,
)

# ══════════════════════════════════════════════════════════════
# 保留的非 System B 模块 (不依赖 SkillDispatcher)
# ══════════════════════════════════════════════════════════════

# persistence.py - 纯数据持久化，无 System B 依赖
from .persistence import (
    save_chat_history as _save_chat_history,
    save_task_log as _save_task_log,
    get_system_prompt as _get_system_prompt,
)

# 覆盖 v2_adapter 中的存根实现
save_chat_history = _save_chat_history
save_task_log = _save_task_log
get_system_prompt = _get_system_prompt

# chat_handler.py - 纯聊天逻辑，无 System B 依赖
from .chat_handler import handle_chat as _handle_chat_orig
# handle_chat 已被 v2_adapter 覆盖，保留原版作为备选
_handle_chat_original = _handle_chat_orig

# task_utils.py 已随 c12fb53 (System B 清空) 删除 — 曾在此 from .task_utils import
# 覆盖 v2_adapter 存根, 残留引用导致 import core.handlers 整体 ModuleNotFoundError。
# 现 convert_action_to_natural_language / process_task_with_processor 以 v2_adapter 存根为准
# (上方 L53-54 已从 v2_adapter 导入, 直接覆盖本块后仍留在命名空间与 __all__)。

# code_fallback.py - 代码降级，无 System B 依赖
from .code_fallback import try_code_generation as _try_code_generation
try_code_generation = _try_code_generation

# workflow_handler.py - 工作流，无 System B 依赖
from .workflow_handler import handle_automation_workflow as _handle_automation_workflow
handle_automation_workflow = _handle_automation_workflow

# ══════════════════════════════════════════════════════════════
# 导出列表
# ══════════════════════════════════════════════════════════════

__all__ = [
    # 全局状态
    "set_global_refs",
    "_check_global_refs",
    "get_dispatcher",
    "get_processor",
    "get_planner",
    "is_db_initialized",
    "_dispatcher",
    "_processor",
    "_planner",
    "_db_initialized",
    
    # 上下文记忆
    "bfs_processor",
    "short_term_memory",
    "add_to_context_memory",
    "get_context_for_llm",
    "search_context_by_keywords",
    
    # 持久化
    "save_chat_history",
    "save_task_log",
    "get_system_prompt",
    
    # 处理器
    "handle_automation_workflow",
    "handle_chat",
    "handle_single_step",
    "handle_multi_step",
    "handle_multi_step_streaming",
    
    # 工具函数
    "try_code_generation",
    "convert_action_to_natural_language",
    "process_task_with_processor",
]