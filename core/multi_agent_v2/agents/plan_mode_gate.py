"""Plan-only mode (规划模式) 双门 — 可见层剔除 + 执行层结构化拒绝。

设计 (2026-11-20, 用户 GO; 照 /think 链路 + 弹窗):
- /plan 开关 → ctx.plan_only_mode。本轮**只产出计划**，禁止副作用；
- **但允许只读探查** (read_file / search / web / skill / 只读 MCP 查询)——
  帮写更靠谱的计划，仍零副作用（用户拍板：MCP 与 Skill 必须可用，
  否则规划能力非常有限）；
- 唯一写通道: write_file 限死 ~/.xiaolei/plans/<sid> 目录（+ write_todos 清单）；
- XIAOLEI_PLAN_STRICT=1 → 零工具纯文本: 只留 write_todos / update_goal / 计划文件写。

双门语义:
1. 可见层: get_tools_for_task 把 PLAN_ONLY_BLOCKED_BUILTIN 进 disallowed，
   LLM 工具表里根本看不到执行类工具（第一道，减少幻觉）；
2. 执行层: tool_executor._execute_tool_call_impl dispatch 前过
   plan_mode_exec_gate() —— 幻觉/绕出来的工具 → 结构化拒绝（plan_mode_denied），
   附引导语「计划模式下只能写计划」。MCP 工具名启发式判定改世界类。
"""
from __future__ import annotations

import os
import re
from typing import List, Optional

# ── 内置执行类工具 — plan 模式一律不给（改世界/派工） ─────────────────────
PLAN_ONLY_BLOCKED_BUILTIN = (
    "edit_file",
    "execute_shell",
    "execute_python",
    "task",
    "orchestrate",
)

# 控制面/只读白名单 — plan 模式放行（write_todos 把步骤变清单、update_goal 收尾）
_PLAN_READONLY_ALWAYS = frozenset({
    "write_todos",
    "update_goal",
    "read_file",
    "search_files",
    "web_search",
    "web_extract",
    "fetch_url",
    "skill",
    "list_skills",
    "readonly_shell",
    "search_history",
})

# strict 模式只保留这些（零工具纯文本 + 计划写通道）
_PLAN_STRICT_KEEP = frozenset({"write_todos", "update_goal"})

# ── 规划收尾提示词 — 计划去腐化 + 单一真相源 (2026-12-05) ────────────────────
# 规划轮只做只读探查, 对现状的描写是「推测」而非「事实」; 执行轮一动手就会被证伪。
# 因此计划文件只写稳定意图, 易腐的「现状」留给执行轮现场核对; 收尾催改时注入此段。
PLAN_MODE_WRAPUP_PROMPT = (
    "【计划去腐化】计划文件只写三类稳定内容: 验收标准 / 步骤意图 / 决策约束; "
    "现状一律由执行轮现场核对。规划轮只做只读探查, 禁止把只读推测标注为"
    "'已核实事实'或'已核实现状表'。\n"
    "【单一真相源】write_todos 清单是唯一进度载体; 批准的计划只做意图参考, "
    "不在计划里重复列进度; spec / 需求文档只做验收基准。"
)


def plan_mode_wrapup_prompt() -> str:
    """规划收尾提示词: 去腐化 + 单一真相源, 由完成门注入 forced_instructions。"""
    return PLAN_MODE_WRAPUP_PROMPT

# ── MCP 工具名启发式: 改世界动词 vs 只读动词（取首 token, 可预测） ────────
_MCP_MUTATION_VERBS = frozenset({
    "create", "make", "update", "upsert", "delete", "remove", "destroy",
    "write", "put", "post", "patch", "push", "modify", "change", "set",
    "send", "publish", "install", "uninstall", "register", "upload",
    "deploy", "execute", "exec", "run", "start", "stop", "enable",
    "disable", "add", "append", "cancel", "approve", "reject", "apply",
    "commit", "checkout", "merge", "rebase", "clone", "sync", "transfer",
    "purchase", "buy", "book", "pay", "refund", "reserve", "order",
    "place", "schedule", "open", "close", "toggle", "kill", "restart",
    "reset", "clear", "clean", "format", "init", "migrate", "issue",
})
_MCP_READ_VERBS = frozenset({
    "search", "query", "list", "fetch", "read", "view", "lookup", "check",
    "inspect", "analyze", "describe", "show", "find", "get", "info",
    "status", "history", "browse", "preview", "test", "validate", "verify",
    "monitor", "watch", "trace", "log", "explain", "suggest", "recommend",
    "load", "dump", "diff", "compare", "scan", "grep",
})
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def plan_mode_strict() -> bool:
    """XIAOLEI_PLAN_STRICT=1/true/yes → 零工具纯文本规划。"""
    return os.environ.get("XIAOLEI_PLAN_STRICT", "").strip().lower() in ("1", "true", "yes")


def plan_dir() -> str:
    """计划落盘目录: ~/.xiaolei/plans（绝对路径, 测试可 monkeypatch HOME）。"""
    return os.path.join(os.path.expanduser("~"), ".xiaolei", "plans")


def plan_file_path(session_id: str = "") -> str:
    """指定计划文件: ~/.xiaolei/plans/<sid>.md"""
    _sid = re.sub(r"[^A-Za-z0-9._-]", "_", str(session_id or "default"))[:80] or "default"
    return os.path.join(plan_dir(), f"{_sid}.md")


def _in_plan_dir(path: str) -> bool:
    """write_file 目标是否落在 plans 目录内（唯一写通道）。"""
    raw = str(path or "").strip()
    if not raw:
        return False
    target = os.path.normpath(os.path.expanduser(raw))
    base = plan_dir()
    return target == base or target.startswith(base + os.sep)


def _first_token(name: str) -> str:
    """工具名首 token: snake_case 按下划线切, 驼峰在大小写边界切。"""
    n = str(name)
    mcp_prefix = re.match(r"^mcp__[a-z0-9_-]+__", n)
    if mcp_prefix:
        n = n[mcp_prefix.end():]
    n = _CAMEL_SPLIT_RE.sub("_", n)
    return n.split("_", 1)[0].lower()


def mcp_tool_is_mutation(name: str) -> bool:
    """MCP 工具名启发式: 首 token 是改世界动词 → 拒; 只读动词 → 放。

    未命中任何动词 → False（放行，由执行层未知工具检查兜底；
    宁放行不误杀只读，副作用由执行层结构化拒绝拦）。
    """
    tok = _first_token(name)
    if tok in _MCP_READ_VERBS:
        return False
    return tok in _MCP_MUTATION_VERBS


def plan_mode_visibility_blocked() -> List[str]:
    """可见层: get_tools_for_task 应追加进 disallowed 的内置工具名。

    正常模式 = 5 个执行类内置（LLM 工具表里看不到 → 减少幻觉）；
    strict 模式追加 read/write 类，逼近零工具。
    """
    names = [str(n) for n in PLAN_ONLY_BLOCKED_BUILTIN]
    if plan_mode_strict():
        # 严格: 连只读/读探也收紧（计划纯文本产出）
        names += ["write_file", "read_file", "search_files",
                  "web_search", "web_extract", "fetch_url", "readonly_shell"]
    return names


def plan_mode_plan_written(ctx) -> bool:
    """规划模式完成门①: 本会话是否成功写进过 plans 目录 (write_file 落在 _in_plan_dir)。

    2026-11-26 用户拍板「规划模式开白名单, 不触发契约物检查, 只检查有没有写计划」:
    判定只看 ctx.tool_results 里成功的 write_file, 目标路径在 plans 目录内即算
    「写入计划」。严格模式 (XIAOLEI_PLAN_STRICT=1) 零工具纯文本, 无 write_file
    通道 → 以 final_answer 非空视为「已把计划写进文本」, 不判缺。
    """
    if plan_mode_strict():
        return bool(str(getattr(ctx, "final_answer", "") or "").strip())
    base = plan_dir()
    for r in getattr(ctx, "tool_results", None) or []:
        r = r or {}
        tc = (r.get("tool_call") or {})
        if tc.get("name") != "write_file" or not r.get("success"):
            continue
        raw = str((tc.get("arguments") or {}).get("path", "")).strip()
        if not raw:
            continue
        target = os.path.normpath(os.path.expanduser(raw))
        if target == base or target.startswith(base + os.sep):
            return True
    return False


def plan_mode_todos_created(ctx) -> bool:
    """规划模式完成门②: 本会话是否成功调过 write_todos (带非空 todos)。

    与门①同级, 但口径从宽: 用户「规划模式就是写计划然后写 todo」——缺 todo 只软
    提醒一次, 不判死 (与「非必要必须」口径一致)。
    """
    for r in getattr(ctx, "tool_results", None) or []:
        r = r or {}
        tc = (r.get("tool_call") or {})
        if tc.get("name") != "write_todos" or not r.get("success"):
            continue
        todos = ((tc.get("arguments") or {}).get("todos")) or []
        if todos:
            return True
    return False


def plan_mode_completion_gate(ctx) -> tuple:
    """规划模式完成门 (2026-11-26 用户拍板) — 白名单: 不触发契约物/验证器/数据
    grounding 检查, 只查①写入计划 ②建 todo。

    返回 (blocked, reason) 与 _verification_evidence_gate 同形, 由
    react_core._verification_evidence_gate 在 plan_only_mode 下直接委托:
      - 无 final_answer 且未声明完成 → 中间轮不打扰 (False, "")。
      - 计划缺失: 有界催改 ≤2 次 (注入 forced_instructions 指向计划文件,
        清 final_answer/_agent_declared_complete), 第 3 次起放行并打
        _plan_mode_incomplete 标记 (非完成类归因, 可 -c 续接)。
      - 计划已写但 todo 缺失: 只软提醒一次 (_plan_mode_todos_missing 标记),
        放行不判死。
    永不挂「继续修/收手」弹窗、永不压 verification_*/completion_contract_unmet
    归因 —— 那是交付物型任务专用, 规划模式不适用。
    """
    if not (
        getattr(ctx, "final_answer", None)
        or getattr(ctx, "_agent_declared_complete", False)
    ):
        return False, ""
    if not plan_mode_plan_written(ctx):
        nudges = int(getattr(ctx, "_plan_mode_plan_nudges", 0) or 0)
        if nudges < 2:
            ctx._plan_mode_plan_nudges = nudges + 1
            ctx.forced_instructions = (
                f"{ctx.forced_instructions}\n\n"
                if getattr(ctx, "forced_instructions", "")
                else ""
            ) + (
                "⚠️ 规划模式收尾检查: 尚未见写入 plans 目录的计划文件, 也没建步骤清单。"
                f"请先用 write_file 把计划写进 {plan_file_path(getattr(ctx, 'session_id', ''))}"
                " 并用 write_todos 把步骤列成清单, 再 update_goal(complete) 收尾。"
                f"\n{plan_mode_wrapup_prompt()}"
            )
            ctx.final_answer = ""
            ctx._agent_declared_complete = False
            return True, "plan_not_written"
        # 催改用尽 → 放行但如实标记 (非完成类归因, 供 -c 续接 + 事后诊断)
        ctx._plan_mode_incomplete = True
        return False, ""
    if not plan_mode_todos_created(ctx):
        if not getattr(ctx, "_plan_mode_todos_nudged", False):
            ctx._plan_mode_todos_nudged = True
            ctx.forced_instructions = (
                f"{ctx.forced_instructions}\n\n"
                if getattr(ctx, "forced_instructions", "")
                else ""
            ) + (
                "提示: 计划文件已写, 但还没用 write_todos 把步骤列成清单。"
                "列好清单再收尾, 方便执行期跟踪进度。"
                f"\n{plan_mode_wrapup_prompt()}"
            )
            ctx.final_answer = ""
            ctx._agent_declared_complete = False
            return True, "plan_todos_missing"
        ctx._plan_mode_todos_missing = True
        return False, ""
    return False, ""


def plan_mode_exec_gate(tool_name: str, arguments, ctx) -> Optional[str]:
    """执行层门: 返回 None = 放行; 返回文本 = 结构化拒绝理由（LLM 可读引导语）。

    只有 ctx.plan_only_mode=True 时调用方才会进来（调用方在 dispatch 前查）。
    """
    tool_name = str(tool_name or "")
    args = arguments if isinstance(arguments, dict) else {}

    if plan_mode_strict():
        # 零工具纯文本: 只有 write_todos / update_goal / 计划文件写
        if tool_name in _PLAN_STRICT_KEEP:
            return None
        if tool_name == "write_file" and _in_plan_dir(args.get("path", "")):
            return None
        return (f"[规划模式·strict 拒绝] 严格规划模式是零工具纯文本: 只允许写计划文件 "
                f"({plan_file_path(getattr(ctx, 'session_id', ''))})。{tool_name} 不可用 —"
                " 直接用文本写计划, 不要动手。完成只能通过验证门自然达成，不再有 write_todos / update_goal 控制面工具。")

    # ── 正常模式: 只读探查 + 只读 MCP/Skill 放行 ──
    if tool_name in _PLAN_READONLY_ALWAYS:
        return None
    if tool_name in PLAN_ONLY_BLOCKED_BUILTIN:
        return (f"[规划模式拒绝] {tool_name} 是执行类工具, 计划模式下不可用。"
                "你只能写计划: 可用只读探查 (read_file/search/web/只读MCP查询/Skill) "
                "把信息摸清楚, 然后用 write_file 写计划文件列步骤; "
                "计划完成后通过验证门自然达成, 由用户决定是否执行。")
    if tool_name == "write_file":
        if _in_plan_dir(args.get("path", "")):
            return None
        return (f"[规划模式拒绝] 计划模式下 write_file 只能写计划文件 "
                f"({plan_file_path(getattr(ctx, 'session_id', ''))})，"
                f"目标 {args.get('path', '?')} 不在 plans 目录 — 不许改任何代码/文件。"
                "把要做的改动写进计划文本里, 等用户批准执行。")

    # ── MCP / 其他工具: 改世界动词启发式 ──
    if mcp_tool_is_mutation(tool_name):
        return (f"[规划模式拒绝] {tool_name} 是改世界类操作 (创建/更新/删除/下单等), "
                "计划模式禁止副作用。改用只读查询类工具 (search/get/query/list/status 等) "
                "收集信息写进计划; 需要真正执行的操作写进步骤里, 等用户批准。")

    # 未命中黑名单但也不认识 → 查注册表: 真不存在就是幻觉
    try:
        from core.multi_agent_v2.tools.tool_registry import get_tool_registry
        _reg = get_tool_registry()
    except Exception:
        _reg = None
    if _reg is not None:
        try:
            if _reg.get_tool(tool_name) is None:
                return (f"[规划模式拒绝] {tool_name} 不在工具表里 (幻觉或拼写错误)。"
                        "计划模式下你只能写计划: 用只读工具核实信息, 把执行动作写进步骤。")
        except Exception:
            pass
    return None
