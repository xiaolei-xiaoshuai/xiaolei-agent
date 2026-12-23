"""回归: 工具表的"承重子代理集"必须始终可见。

2026-10-22 dive 真机根因之一 (`9c67867c`):
  `max_tools=20` 的头部切片把 `wait_agent` / `list_agents` 裁掉了, 但
  `interrupt_agent` / `read_agent_history` 被 L3 交换法保住了。主代理看不到
  `wait_agent`, 只能 `task` 一个"等待并收集两个后台子代理结果"的子代理
  (`572b0c71d025`) —— 它自己占一个并发槽 + 300s 墙钟, 最后超时, 真正该用的
  工具一次没被调用。

修复语义 (protected-first, 不是简单扩 `_ESCAPE_FAMILY`):
  六个承重工具先占位 —— task / orchestrate / wait_agent / list_agents /
  interrupt_agent / read_agent_history; 剩余名额才按原优先级填。总数仍 <= max_tools。
  简单扩 `_ESCAPE_FAMILY` 会把 task/orchestrate 挤出头部, 所以必须用保护集。

守卫目标:
  1) max_tools=20 时六个承重工具全部在表里, 且 len <= 20
  2) disallowed 仍然优先 (保护集不能绕过显式约束)
  3) max_tools 很小 (3) 时不崩、不超限
  4) 小 registry (没有这些工具) 零变化
"""
import pytest

from core.multi_agent_v2.tools.tool_registry import (
    ALWAYS_KEEP_TOOLS,
    SERVER_BUILTIN,
    ToolDefinition,
    ToolRegistry,
)

LOAD_BEARING = (
    "task",
    "orchestrate",
    "wait_agent",
    "list_agents",
    "interrupt_agent",
    "read_agent_history",
)


def _td(name, server=SERVER_BUILTIN):
    return ToolDefinition(name=name, description=f"{name} desc", parameters={}, server=server)


def _mk_registry(names):
    reg = ToolRegistry()
    reg._initialized = True
    reg._mcp_registry = {}
    reg._tools = {n: _td(n) for n in names}
    return reg


def _names(tools):
    return [t.name for t in tools]


# 模拟真实顺序: 承重工具散落在 20 名之外/之内, 而不是整齐排在最前面。
# 这样测试的是"保护集"语义, 不是"它们刚好在头部"。
_REALISH_ORDER = [
    "web_search", "web_extract", "fetch_url", "read_file", "write_file",
    "patch", "edit_file", "search_files", "execute_python", "execute_shell",
    "git", "write_todos", "task", "orchestrate", "skill",
    "search_history", "followup_task",
    "mcp_a", "mcp_b", "mcp_c", "mcp_d", "mcp_e",
    "list_agents", "wait_agent", "interrupt_agent", "read_agent_history",
    "mcp_f",
]


@pytest.mark.asyncio
async def test_load_bearing_tools_survive_max_tools_20():
    reg = _mk_registry(_REALISH_ORDER)
    tools = await reg.get_tools_for_task("分析项目", max_tools=20)
    got = set(_names(tools))

    missing = [n for n in LOAD_BEARING if n not in got]
    assert not missing, f"承重工具被切片裁掉: {missing}; got={_names(tools)}"
    # 提示词明确依赖的入口也不能被 20 名切片挤掉
    for n in ("skill", "search_history"):
        assert n in got, f"{n} 被切片裁掉; got={_names(tools)}"
    assert len(tools) <= 20, f"不能突破 max_tools: {len(tools)}"


@pytest.mark.asyncio
async def test_disallowed_still_wins_over_protected_set():
    """保护集不能绕过 Agent 类型硬约束: 子代理禁用 task 时不能强塞回来。"""
    reg = _mk_registry(_REALISH_ORDER)
    tools = await reg.get_tools_for_task(
        "分析项目", max_tools=20, disallowed=["task"]
    )
    got = set(_names(tools))

    assert "task" not in got
    assert "wait_agent" in got, "只禁用 task, 不应连带裁掉 wait_agent"
    assert "list_agents" in got


@pytest.mark.asyncio
async def test_small_max_tools_does_not_crash_or_overflow():
    reg = _mk_registry(_REALISH_ORDER)
    tools = await reg.get_tools_for_task("分析项目", max_tools=3)
    assert len(tools) <= 3
    # 小上限时按保护集声明顺序优先, 至少要有 task (主代理派工入口)
    assert "task" in {t.name for t in tools}


@pytest.mark.asyncio
async def test_small_registry_without_load_bearing_is_unchanged():
    reg = _mk_registry(["read_file", "write_file"])
    tools = await reg.get_tools_for_task("x", max_tools=20)
    assert _names(tools) == ["read_file", "write_file"]
