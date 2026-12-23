"""project_memory_save — 让 agent 把项目级长期记忆写入文件态记忆库。

薄模块：handler + ToolDefinition 构造器，由 tool_registry._SANDBOX_TOOL_DEFS 载入。
项目标识由 cwd 推导，会话号从 ctx._session_id 取，均与调用方解耦。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

# 注意：tool_result / tool_registry 都延迟到函数内 import。
# 本模块被 tool_registry 顶部 import（注册工具），若这里顶部再 import tools 包会成环。

CATEGORIES = ("user", "feedback", "project", "reference")


async def _handle_project_memory_save(args: Dict, ctx=None) -> Dict:
    """写入/更新一条项目记忆（category + title 定位，同 title 覆盖）。"""
    category = str(args.get("category", "")).strip()
    title = str(args.get("title", "")).strip()
    content = str(args.get("content", "")).strip()
    if category not in CATEGORIES:
        return err(f"category 必须是 {CATEGORIES} 之一，收到 {category!r}", retryable=False)
    if not title or not content:
        return err("title 与 content 都不能为空", retryable=False)

    from ..multi_agent_v2.tools.tool_result import err, ok

    summary = args.get("summary")
    session_id = args.get("source_session_id")
    if not session_id and ctx is not None:
        session_id = str(getattr(ctx, "_session_id", "") or "")

    try:
        from .project_memory import save_memory
        result = save_memory(
            category, title, content,
            summary=str(summary) if summary else None,
            source_session_id=str(session_id) if session_id else None,
        )
    except Exception as e:  # noqa: BLE001
        return err(f"项目记忆写入失败: {e}", retryable=False)

    return ok(
        f"已保存项目记忆 [{category}] {title}：\n{content[:500]}",
        title=f"项目记忆 · {category}",
        metadata=result,
    )


def build_tool_def() -> Any:
    """构造 ToolDefinition（导入放在函数内，避免与 tool_registry 循环依赖）。

    描述走 prompts/tools/project_memory_save.txt（与其它工具一致，真正在
    function-calling schema 里告诉 LLM「何时该主动存、如何理解注入记忆」）。
    """
    from ..multi_agent_v2.tools.tool_registry import SERVER_BUILTIN, ToolDefinition
    from ..multi_agent_v2.prompts import get_builder

    return ToolDefinition(
        name="project_memory_save",
        server=SERVER_BUILTIN,
        tags=["memory", "project"],
        description=get_builder().get_tool_desc("project_memory_save"),
        parameters={
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": list(CATEGORIES),
                    "description": "记忆类别",
                },
                "title": {"type": "string", "description": "短标题（作为记录定位键）"},
                "content": {"type": "string", "description": "记忆正文"},
                "summary": {"type": "string", "description": "可选：一句话摘要（进索引）"},
                "source_session_id": {"type": "string", "description": "可选：来源会话 ID"},
            },
            "required": ["category", "title", "content"],
        },
        handler=_handle_project_memory_save,
    )
