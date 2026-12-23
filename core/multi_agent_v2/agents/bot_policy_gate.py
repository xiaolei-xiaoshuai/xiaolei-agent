"""派活 bot 规矩执行层门 (2026-12-12, OMB-bot 间交接 item ① "三条全接上").

背景: bot 档案的行为规矩（permission / alwaysAllow / mcpServers）此前只在 B 的
**自己 web 会话**（session_adapter 轻引擎 ApprovalGate/_AllowlistGate 挂起 + POST /approve）
强制执行；B 被 @ 派活 / coordinate_bots 派子代理时，子代理只带了身份块（soul/记忆/模型），
规矩一条没接 —— 严格 B（permission=ask）的子代理等于无人审批全放行。

headless 语义降级（无活人点 approve）:
  - 只读/控制面工具（read_file/search/web/write_todos/update_goal...）照放 —— 不放连
    起手都不行；
  - 危险副作用工具（execute_shell/execute_python/write_file/edit_file/task/orchestrate
    + MCP 改世界动词类）**必须命中 alwaysAllow 放行集**才放行，未命中 → 结构化拒绝
    （bot_policy_denied），引导语告诉 LLM 换放行集内操作或拆任务。
  - 放行集条目语义与 _AllowlistGate 同源（OMB「Always allow this command」保守口径,
    不做前缀匹配）: 工具名条目=该工具全放行, shell 精确命令条目=仅该命令放行。
  - 非 strict B（permission=auto/full/edits）→ spawn 不建门（ctx.bot_policy_gate 为
    None）, 零改动。

形状对齐 plan_mode_gate.plan_mode_exec_gate: 纯函数 (tool_name, arguments, ctx) →
Optional[str]（None=放行, 文本=拒绝理由）; 配置由 spawn.task 从 bot_context.policy
构建后随 run_react 落到 ctx, 执行层只读 ctx（core 不读档案, 档案在 api 侧装配）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

# web 轻引擎工具名 → core 工具名（alwaysAllow 条目是照 web 会话的 UI 建的,
# 条目里 "run_shell" 对应 core 的 execute_shell; write_file 两侧同名不用映）。
_BOT_POLICY_TOOL_ALIASES: Dict[str, str] = {
    "run_shell": "execute_shell",
}

# 危险副作用内置工具 — strict 门只拦这批（+ MCP 改世界动词类, 见 mcp_tool_is_mutation）。
# 只读/控制面工具不拦: 它们无副作用, 拦了 bot 连任务都接不了（fail-safe 不误杀）。
_BOT_POLICY_DANGEROUS = frozenset({
    "execute_shell",
    "execute_python",
    "write_file",
    "edit_file",
    "task",
    "orchestrate",
})


def normalize_bot_allowlist(entries: Any) -> set:
    """alwaysAllow 条目 → core 侧口径的放行集（工具名条目按 ALIASES 归一, 命令条目原样）。

    与 session_adapter._AllowlistGate 的匹配口径同源: 条目 strip 后入集; 空条目丢弃。
    """
    out = set()
    for e in entries or []:
        s = str(e or "").strip()
        if not s:
            continue
        out.add(_BOT_POLICY_TOOL_ALIASES.get(s, s))
    return out


def _is_mcp_mutation(tool_name: str) -> bool:
    """MCP 工具名改世界判定 — 复用 plan_mode_gate 的动词启发式（单一来源, 不抄一份）。

    **只适用于 mcp__ 前缀名**: 内置工具不走启发式（update_goal 的动词 token "update"
    会被误判成改世界 —— 实测踩到, 2026-12-12）, 内置的危险判定靠 _BOT_POLICY_DANGEROUS。
    """
    n = str(tool_name or "")
    if not n.startswith("mcp__"):
        return False
    try:
        from .plan_mode_gate import mcp_tool_is_mutation
        return mcp_tool_is_mutation(n)
    except Exception:  # noqa: BLE001  门挂了宁放行（危险内置仍拦, 不误杀）
        return False


def _is_bot_policy_dangerous(tool_name: str) -> bool:
    """危险判定单一来源: 内置副作用工具集 或 mcp__ 改世界动词类。"""
    tool = str(tool_name or "")
    return tool in _BOT_POLICY_DANGEROUS or _is_mcp_mutation(tool)


def bot_policy_exec_gate(tool_name: str, arguments: Any, ctx: Any) -> Optional[str]:
    """执行层门: 返回 None = 放行; 返回文本 = 结构化拒绝理由（LLM 可读引导语）。

    只有 ctx.bot_policy_gate 为真（strict bot 派活）才拦; 非 bot 派活 / 非 strict
    B → 门为 None → 直接放行（零回归）。
    """
    gate = getattr(ctx, "bot_policy_gate", None)
    if not gate or not gate.get("strict"):
        return None
    tool = str(tool_name or "")
    args = arguments if isinstance(arguments, dict) else {}

    # 只读/控制面 → 放行（危险判定: 内置副作用集 或 mcp__ 改世界动词, 见 _is_bot_policy_dangerous）
    if not _is_bot_policy_dangerous(tool):
        return None

    allow = gate.get("allow") or set()
    # 条目 == 工具名（core 归一后口径）→ 该工具全部调用放行
    if tool in allow:
        return None
    # 条目 == shell 精确命令（strip 全等, 无前缀匹配）→ 仅该命令放行
    cmd = str(args.get("command") or "").strip()
    if tool == "execute_shell" and cmd and cmd in allow:
        return None

    bot = str(gate.get("bot") or "目标 bot")
    return (
        f"[{bot} 派活规矩拒绝] 「{bot}」档案 permission=ask, 此操作 "
        f"({tool}) 不在其 alwaysAllow 放行集内; 派活环境无审批通道, 已拒绝。"
        "改用放行集内的操作（工具名条目=该工具全放行, shell 条目=仅该条精确命令）; "
        "确实需要未放行的操作就停下说明, 由发起方决定, 不要绕过规矩硬做。"
    )
