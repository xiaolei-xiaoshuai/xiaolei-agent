"""
ReActCore — V2 unified_agent 内部的 ReAct 循环执行器

本文件是 core.multi_agent_v2.agents.unified_agent.run_unified() 的底层实现：
- unified_agent.run_unified(mode="react") 调用本文件的 run_react()
- 通过 MiddlewareChain 实现洋葱式 middleware 串联
- LLM → Tool → Observation → 继续/结束

5 个 profile（EXPLORE/BUILD/ANALYZE/GENERAL/ORCHESTRATOR）都共享同一套
ReAct 循环，差异仅在 system_hint 提示词（见 subagent/types.py PROFILE_PERMISSIONS）。

注意：早期注释里的 "V1 队长-队员" 描述已废弃 — core/agent_system.py 不存在，
请不要在 docstring 里再引用 V1 架构。

拆分后的模块：
  - tool_evaluator: 工具结果评估与格式化
  - tool_parser: 工具调用解析
  - tool_executor: 工具执行与并行调度
  - file_validator: 文件内容检测与补全
  - plan_manager: 计划生成与Replan
"""

import asyncio
import contextvars
import json
import logging
import os
import re
import sys
import tempfile
import time
from collections import deque
from typing import Any, Dict, List, Optional

from core.errors import is_payload_too_long, is_context_overflow
from core.multi_agent_v2.agents.quality_agent import QualityAgent
from core.multi_agent_v2.agents.subagent.spawn import _SUBAGENT_IDLE_TIMEOUT
from core.multi_agent_v2.agents.task_progress import TaskProgress

# ── 子代理首调预算 (2026-10-20, 治"provider 慢但活"被 60s 误杀) ──────────────
# 事故: Agnes 在 4 个子代理并发时 TTFT 从 10s 膨胀到 68-69s (实测 4 并发 × 7.2k
# system prompt: 10.5 / 23.3 / 68.3 / 69.3s), 而首调看门狗固定 60s → 把"排队慢"
# 判成"死了", 4 个子代理全灭 (deerflow 分析事故, 2026-10-20 16:13)。
# 固定值在"慢 provider + 扇出"下必然误杀, 改成自适应:
#   预算 = clamp(base + 15s×在飞数 + 2.5×观测中位数, base, cap)
# base 默认 120s (与通用 LLM 调用超时同量级), cap 180s (外层 300s 仍兜底)。
# 超时也不再判死 → exit_reason=llm_unavailable_suspended (可续/可重派)。
_SUBAGENT_FIRST_CALL_BASE = 120.0
_SUBAGENT_FIRST_CALL_MAX = 180.0
_SUBAGENT_FIRST_CALL_PER_INFLIGHT = 15.0
_LLM_INFLIGHT = 0  # 当前在飞 LLM 调用数 (同进程, 主/子代理共享)
_LLM_LATENCY: deque = deque(maxlen=20)  # 最近成功调用的端到端耗时 (秒)


def _subagent_first_call_cap() -> float:
    """首调预算上限 (env 可覆盖, 但不得突破外层 _SUBAGENT_TIMEOUT 的安全区)。"""
    try:
        return max(
            1.0,
            float(
                os.environ.get(
                    "XIAOLEI_SUBAGENT_FIRST_CALL_MAX", _SUBAGENT_FIRST_CALL_MAX
                )
            ),
        )
    except Exception:
        return _SUBAGENT_FIRST_CALL_MAX


def _subagent_first_call_budget() -> float:
    """子代理首调超时预算 (秒) — 纯函数, 无副作用, 便于守卫直接断言。

    三个来源叠加 (取最大再封顶):
      1. 基线 base (默认 120s; env XIAOLEI_SUBAGENT_FIRST_CALL_BASE);
      2. 在飞并发 ×15s — provider 排队时, 后发的请求确实要等前序完成;
      3. 最近成功调用的中位数 ×2.5 — provider 整体变慢时自动放宽 (≥3 个样本才启用)。
    """
    try:
        base = float(
            os.environ.get(
                "XIAOLEI_SUBAGENT_FIRST_CALL_BASE", _SUBAGENT_FIRST_CALL_BASE
            )
        )
    except Exception:
        base = _SUBAGENT_FIRST_CALL_BASE
    cap = _subagent_first_call_cap()
    base = min(max(1.0, base), cap)

    budget = base + _SUBAGENT_FIRST_CALL_PER_INFLIGHT * max(0, _LLM_INFLIGHT)
    if len(_LLM_LATENCY) >= 3:
        try:
            _s = sorted(float(x) for x in _LLM_LATENCY)
            _median = _s[len(_s) // 2]
            budget = max(budget, 2.5 * _median)
        except Exception:
            pass
    return min(max(budget, base), cap)


def _rag_enabled() -> bool:
    """RAG 联网检索是否启用（默认关闭，2026-10-23）。

    默认关闭的原因见 `on_llm_invoke` 里的 RAG 注释：普通问答/代码/文件分析
    不需要联网，DuckDuckGo 在受限网络下每次 10s 超时，失败还会被后续步骤
    反复重试。只有显式 `XIAOLEI_ENABLE_RAG=1`（1/true/yes/on）才启用。
    """
    return os.environ.get("XIAOLEI_ENABLE_RAG", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


# ponytail: 进行时意图 — 含"现在我/接下来/让我"的文本是"宣布下一步"，不是完成声明。
# deepseek Ralph 语义：complete 需要 evidence + 无 nextSteps；带进行时意图的文本
# 不构成有效完成（真实测试：'文件已写入桌面。现在我验证 JS 逻辑...' 被误存为最终结果）
_PENDING_INTENT_RE = re.compile(
    # 匹配进行时意图、询问/提议型句式，但排除回答型句式和解释性句式
    # 负向前瞻：排除"让我告诉你"/"I'll tell you"/"我需要"/"I need to"/"Let me answer"/"Let me explain"
    r"(?!(?:让我告诉你|I'll tell you|我需要|I need to|Let me answer|Let me explain|Let me tell)\b)"
    r"(?:现在我|接下来我?要?|让我先|首先我|然后我|我正在|我准备|I will|I'm going to|I'm about to|是否需要|要不要|能否|可以吗|需不需要|请允许我|让我来|Should I|Do you want me|Can I)"
)
from core.multi_agent_v2.prompts import get_builder
from core.multi_agent_v2.tools.json_util import safe_parse_json

from .completion_contract import evaluate_completion_contract, strip_agent_scaffold, contract_progress_block
from .context_budget import ContextBudgetManager
from .file_validator import validate_file_content
from .middleware import (
    BaseMiddleware,
    MiddlewareChain,
    PlanStep,
    RunContext,
    parse_qc_verdict,
    QC_ROOT_CAUSES,
)
from .spec_evidence import (
    build_spec_evidence,
    spec_progress,
    spec_diff,
    spec_verify,
    spec_crosscheck_on,
)
from .plan_manager import (
    display_plan,
    generate_plan,
    replan_failed,
    steps_summary,
    update_step_status,
)

# 主打印流人话化 (M1): 工具打印行复用 TUI 事件契约的确定性摘要函数,
# 不新造 LLM 文案 — args_summary 出意图短句, result_summary 出结果首行。
from .subagent.events import args_summary, result_summary
from .text_utils import humanize_tool_intent, strip_thinking_blocks

# 导入拆分后的模块
from .tool_evaluator import format_tool_result, get_error_suggestion
from .tool_executor import (
    DEFAULT_TIMEOUT,
    TOOL_TIMEOUTS,
    execute_tool_call,
    execute_tool_calls_parallel,
    lookup_server,
)
from .tool_parser import has_tool_call_markup, parse_tool_calls

logger = logging.getLogger(__name__)

# 控制面工具 — 结果只是系统回执（"完成声明已记录" / "待办已更新"），
# 不是给用户看的答复正文。收尾兜底必须跳过它们，否则用户拿到的"回答"
# 会是一句系统确认（2026-10-27 真机 cli.py 现场: 模型只调 update_goal 不写正文,
# 收尾把回执当答案打印 + DB 里零 assistant 行 → 用户看到"执行完了没回复"）。
# 控制面工具：write_todos / update_goal 供 agent 自主声明进度与完成，
# 完成判定最终由验证门（data_reference_gate / verifier_evidence_gate /
# selftest_gate / contract_gate）基于真实证据做定夺。
_CONTROL_PLANE_TOOLS = frozenset({"write_todos", "update_goal"})

_MAX_ROUNDS = 10
# 2026-11-18 方案 A: goal-round 续轮在轮次耗尽时的**有界**额外轮数上限。
# 续轮还活着(产出型任务 + 无交付物 + 文本不算答案)时不立刻 round_limit 收尾,
# 但最多再给这么多轮, 防止"模型每次都只回一句文本"造成无限续轮。
_GOAL_ROUND_MAX_EXTENSION = 10
# 2026-11-08: 工具表全量暴露 (OpenCode 先例) — 默认 None=不切片。
# 旧写死 20 的头部切片在「MCP 前置」规则下把内置 shell/file/web 整组挤出 LLM 视野
# (session e4cbf139 现场: 主代理坚称「没有 execute_shell / read_file / write_file」)。
# 设 env XIAOLEI_MAX_TOOLS=<正整数> 才做尾部截断 (回滚/调试用)。
_MAX_TOOLS_DEFAULT: Optional[int] = (
    int(os.environ["XIAOLEI_MAX_TOOLS"])
    if (os.environ.get("XIAOLEI_MAX_TOOLS") or "").strip()
    else None
)
_MAX_STEPS_PER_ROUND = 15  # 每轮 ReAct 最大步骤数（LLM→工具循环）

# ── 刀 2 (2026-10-11, 对齐 OpenCode getEnvironmentInfo): 项目地图缓存 ──
# 顶层目录树 (前 2 层) 算一次, 每轮 system 组装复用, 防每轮重算 OS。
# LLM 路径幻觉 (把仓库根写成 ~/xxx 查空) 时, 下一轮 system 再拍一次真实地图, 就地纠正。
_PROJECT_MAP_CACHE: Dict[str, Dict[str, str]] = {}  # cwd -> {root, map}


def _build_project_map(cwd: str) -> Dict[str, str]:
    """刀 2: 返回 {root, map} — 真实仓库根 + 顶层目录树 (前 2 层, 每层最多 20 项)。

    对齐 OpenCode coder.go getEnvironmentInfo 的 <project> 块: 把"真实环境"
    喂给 LLM, 治路径幻觉。map 只列目录 (不列文件, 防超长), 按 cwd 缓存。
    永不抛: 任何 IO 失败降级为 root only, map 空串。
    """
    global _PROJECT_MAP_CACHE
    if cwd in _PROJECT_MAP_CACHE:
        return _PROJECT_MAP_CACHE[cwd]
    lines: List[str] = []
    try:
        _top = sorted(os.listdir(cwd))[:20]
        for _entry in _top:
            if _entry.startswith(".") or _entry in (
                "__pycache__",
                ".git",
                "node_modules",
                ".venv",
            ):
                continue
            _p = os.path.join(cwd, _entry)
            if os.path.isdir(_p):
                lines.append(f"  {_entry}/")
                try:
                    _sub = sorted(os.listdir(_p))[:15]
                    for _s in _sub:
                        if not _s.startswith(".") and _s not in ("__pycache__",):
                            _suffix = "/" if os.path.isdir(os.path.join(_p, _s)) else ""
                            lines.append(f"    {_s}{_suffix}")
                except Exception:
                    pass
    except Exception:
        lines = []
    _map = "\n".join(lines)
    _PROJECT_MAP_CACHE[cwd] = {"root": cwd, "map": _map}
    return _PROJECT_MAP_CACHE[cwd]


# ═══════════════════════════════════════════════════════════════════
# 提示词模块 — 按任务类型按需组装（从 prompts/ .txt 文件加载）
# ═══════════════════════════════════════════════════════════════════


def _ledger_log_module(
    user_id: str,
    session_id: str,
    role: str,
    content: str,
    task: str = "",
    tool: str = "",
    tool_success=None,
    tool_args: str = "",
) -> None:
    """模块级账本写入（供 middleware 类方法使用；run_react 内有闭包版 _ledger_log）"""
    try:
        from core.memory.conversation_ledger import append_entry

        append_entry(
            user_id or "default_user",
            session_id,
            role,
            content,
            task=task[:200],
            tool=tool,
            tool_success=tool_success,
            tool_args=tool_args,
            full=True,
        )
    except Exception:
        pass


def _llm_round_ledger(ctx, phase: str, **fields) -> None:
    """LLM 轮起讫落 conversation_ledger（role="llm_round", 2026-11-09）。

    动机 (cdd6e9ae 128.5min 会话): 两个 LLM 轮之间出现长空档（排队/限流/思考），
    账本里却完全没有 LLM 轮的痕迹 → 事后翻不到"哪一轮慢、用的哪个模型、
    花了多少 token"。起行 phase="invoking"、讫行 phase="done"（带 elapsed_s +
    取自 ctx.last_usage 的 model / prompt_tokens / completion_tokens）。

    只写 conversation_ledger，**不进** SQLite messages 表 —— 账本是档案室，
    UI 会话流不该被这类机器心跳污染。永不抛（账本写失败不影响主循环）。
    """
    try:
        uid = str(getattr(ctx, "user_id", "") or "")
        sid = str(
            getattr(ctx, "_session_id", None) or getattr(ctx, "session_id", "") or ""
        )
        if not sid:
            return
        payload: Dict[str, Any] = {"phase": phase}
        for k, v in fields.items():
            if v is not None:
                payload[k] = v
        if phase == "done":
            _u = getattr(ctx, "last_usage", None)
            if isinstance(_u, dict):
                for k in ("model", "prompt_tokens", "completion_tokens"):
                    if k in _u and payload.get(k) in (None, ""):
                        payload[k] = _u[k]
            # P0-7 遗留修: 上游不带 usage → model 空; 回退本轮实际模型名
            if payload.get("model") in (None, ""):
                payload["model"] = str(getattr(ctx, "last_model", "") or "")
        if "round" not in payload:
            payload["round"] = int(getattr(ctx, "react_depth", 0) or 0) + 1
        from core.memory.conversation_ledger import append_entry

        append_entry(
            uid or "default_user",
            sid,
            "llm_round",
            json.dumps(payload, ensure_ascii=False),
            task=str(getattr(ctx, "task_description", "") or "")[:200],
        )
    except Exception:
        pass


def _thinking_log_enabled() -> bool:
    """P0-7 (2026-11-30): 思考落盘总门控 —— XIAOLEI_THINKING_LOG 默认 on。

    0/off/false = 关（回滚旧行为：不落盘 + 不注入 thinking_lite 轻指令，
    两处共用这一个开关，不会出现"记了但不教它想"或"教它想但不记"的错位）。
    """
    import os as _os

    return _os.environ.get("XIAOLEI_THINKING_LOG", "on").strip().lower() not in (
        "0", "off", "false")


def _thinking_persist(ctx, text: str) -> None:
    """P0-7 (2026-11-30 ARC14 取证): 逐轮思考内容落 数据库 thinking 表 + 账本 + session artifact。

    动机: 2026-11-30 ARC-14 会话 (d9635dff) 取证发现——LLM 的中间思考文本在
    数据库 / 账本 / session 目录**三层全部没记录** (DB messages 只有 3 条收尾自述,
    账本 llm_round 只有 {phase,step,round,elapsed_s} 标记, conversation_log 的
    [assistant] 块全空), 复盘只能从工具命令形状反推"它是怎么想的"。
    本函数把每轮 LLM 的 reasoning_content (思考型模型) 或 assistant 可见文本
    (普通模型) 按 <thinking>…</thinking> 包裹后三处落盘:
      ① DB `thinking` 表 (session_id/round/model/content, get_thinking 可查;
         不写进 messages 表——C9 停写 + role CHECK 约束, 也不污染 UI 会话流/FTS)
      ② 账本 role="thinking" (search_history 可检索; UI 清洗白名单 DIALOG_ROLES
         不含它、task_continuation 续接回放剔除它, 不灌回模型上下文)
      ③ session artifact reasoning.md **逐轮追加** (旧路径只在 finalize 时一次性写
         ctx._reasoning_parts, wall-kill 会把已跑掉的 76 轮思考全部丢掉)
    门控 XIAOLEI_THINKING_LOG: 默认 on; 0/off/false = 关 (回滚旧行为)。
    永不抛 (思考落盘失败不影响主循环)。
    """
    try:
        import os as _os

        if not _thinking_log_enabled():
            return
        text = (text or "").strip()
        if not text:
            return
        # P0-7 修 (真机 9fcaa9cd 暴露): 空 content 的 JSON 工具调用回复会让
        # _safe_extract 返回哨兵 \u0000JSON_EMPTY_REPLY, 它不以 "{" 开头, 躲过
        # 调用点 startswith("{") 过滤, 被当"思考"落盘 → DB/账本记进垃圾。
        # 落盘前剔除哨兵; 剔完只剩空白 (整条就是哨兵) 则不记 —— 没有真思考就不落。
        text = _strip_empty_reply_sentinel(text)
        if not (text or "").strip():
            return
        cap = int(_os.environ.get("XIAOLEI_THINKING_ENTRY_CAP", "4000") or 4000)
        if cap > 0 and len(text) > cap:
            text = text[:cap] + f"\n…[思考截断, 余 {len(text) - cap} 字未记录]"
        wrapped = f"<thinking>\n{text}\n</thinking>"
        sid = str(
            getattr(ctx, "_session_id", None) or getattr(ctx, "session_id", "") or ""
        )
        if not sid:
            return
        round_no = int(getattr(ctx, "react_depth", 0) or 0) + 1
        _u = getattr(ctx, "last_usage", None)
        model = str(_u.get("model", "")) if isinstance(_u, dict) else ""
        # P0-7 遗留修: 上游不带 usage 时 last_usage.model 为空 → 回退本轮实际
        # 模型名 ctx.last_model (LLM 调用点同步), 不再落 "?"。
        if not model:
            model = str(getattr(ctx, "last_model", "") or "")
        # ① DB thinking 表
        try:
            from core.memory.session_db_standard import StandardSessionDB

            StandardSessionDB().record_thinking(sid, round_no, model, wrapped)
        except Exception:
            pass
        # ② 账本 role="thinking"
        try:
            uid = str(getattr(ctx, "user_id", "") or "")
            from core.memory.conversation_ledger import append_entry

            append_entry(
                uid or "default_user", sid, "thinking",
                json.dumps({"round": round_no, "model": model,
                            "thinking": wrapped}, ensure_ascii=False),
                task=str(getattr(ctx, "task_description", "") or "")[:200],
            )
        except Exception:
            pass
        # ③ session artifact 逐轮追加
        try:
            from core.memory.session_manager import get_session_manager

            get_session_manager().append_artifact(
                "reasoning",
                f"## Round {round_no} · {model or '?'}\n\n{wrapped}\n\n---\n\n",
            )
        except Exception:
            pass
    except Exception:
        pass


def _sqlite_log_message(
    ctx,
    role: str,
    content: str,
    tool_data: Optional[Dict[str, Any]] = None,
    require_subagent: bool = False,
) -> bool:
    """C9 墓碑 (2026-11-17): SQLite `messages` 停写 —— 本函数为 no-op 缝, 直接返 False。

    历史: M8 流式落 SQLite 缝（append-only + 运行内按 (role, content[:200]) 去重 +
    永不抛）。C9 起会话单一真相源完全收敛到 JSONL 账本：
      - user/assistant/tool 流水全量进账本（`_ledger_log_module` / `_ledger_log` /
        `_emit_tool_row`，子代理工具行 C7 起也进账本）；
      - 五个 agent 流水读口已翻 JSONL-first（C8），SQLite 只是零账本老会话兜底；
      - 崩溃/中断后的恢复素材（M8 的原目的）改由账本 + 子代理 JSON 壳检查点 (M6)。
    于是拆双写：缝形保留（签名/全部调用点不变、require_subagent 门控照旧），
    `ctx._sqlite_msg_seen` 去重簿记随 SQLite 写退役。需要回滚时把原函数体
    （safe_record_message 调用）贴回即可。
    """
    return False


def _emit_tool_row(
    ctx,
    tool_name: str,
    ok: bool,
    ledger_result: str,
    ledger_args: str,
    db_tool_content: str,
    tool_data_msg: Dict[str, Any],
) -> None:
    """C7: 工具行落账单一入口 —— JSONL 账本（全量，主/子代理都写）+ SQLite（按角色）。

    旧实现子代理工具行刻意不写账本（M8 注释「子代理 tool 消息只进 SQLite，账本仍不
    写」），是 JSONL 单一真相源对子代理会话的最后一块缺口 —— 子代理跑完，账本里
    只有 user/最终回答，没有实时工具流水，`/agent watch` 之类读口翻 JSONL 会缺。
    这里统一：**账本永远写**（`_ledger_log_module` full 路径），SQLite 按角色分写
    （主代理普通写 / 子代理 `require_subagent=True` 热路径流式）。主代理行为零改动，
    只是子代理多了一条账本写（双写，与 C1 起的账本单一真相源口径一致）。

    `ledger_result` 走账本封顶（调用点已按 C1 截到 8000）；`db_tool_content` 走
    SQLite 归档口径（全量 + 存档路径）。
    """
    _ledger_log_module(
        str(getattr(ctx, "user_id", "") or "") or "default_user",
        str(getattr(ctx, "_session_id", "") or ""),
        "tool",
        f"[{str(ledger_args)[:200] or '(no key arg)'} → {'✅' if ok else '❌'} {ledger_result}",
        task=str(ctx.task_description or ""),
        tool=tool_name,
        tool_success=ok,
        tool_args=str(ledger_args)[:200],
    )
    if getattr(ctx, "_is_subagent", False):
        _sqlite_log_message(
            ctx, "tool", db_tool_content, tool_data_msg, require_subagent=True
        )
    else:
        _sqlite_log_message(ctx, "tool", db_tool_content, tool_data_msg)


# SQLite messages.content 自身在 65535 截断；这里留出格式化前缀/换行的余量。
_DB_TOOL_TEXT_MAX = 65000


def _format_tool_result_for_db(
    tool_name: str, result: Any, ok: bool, arguments: Dict[str, Any]
) -> str:
    """格式化一份**给 SQLite 归档用**的工具结果（不受 2500 字上下文上限约束）。

    2026-10-23 根因: DB 里 tool 行 content 只有 ~500 字（`_ledger_result[:500]`），
    assistant 行只有 2000 字（调用点 `[:2000]`），而工具全文虽然被
    `bound_tool_output` 存到 `~/.xiaolei/truncated/`，DB 却没记存档路径。
    事后回看 DB 只能看到残片，无法复盘"当时到底读到了什么"。

    这里只放宽**归档**；拼给 LLM 的 `result_text` 仍走 2500/工具上限。
    `TypeError` 兼容旧测试替身（只接收 4 个位置参数）。
    """
    try:
        return format_tool_result(
            tool_name, result, ok, arguments, max_content=_DB_TOOL_TEXT_MAX
        )
    except TypeError:
        return format_tool_result(tool_name, result, ok, arguments)


def _truncate_tool_content(tool_name: str, content: str) -> str:
    """累积到对话历史前对工具结果做二次截断（保头尾、剪中间）。

    2026-11-23: JS编排 integrator 节点需要读取多个上游 .js 模块（每文件
    10-20KB），原先统一 8192 字符截断导致 agent 看不到完整代码 → 无法集成 →
    completion_contract 判"缺少必需文件" → 整条 DAG 失败。
    现在 read_file 结果按文件大小给足预算（上限 48K），其它工具维持 8K 截断。

    2026-11-26 (v2_result 根因): execute_shell/execute_python 结果上限放宽
    到 50000（对齐 dynamic_output_limit 高档），否则前两闸放大到 50000 长
    工具结果到这里又被 8192 砍掉 —— 中段恢复白做。
    """
    if tool_name in ("read_file", "read"):
        _read_limit = 49152
    elif tool_name in ("execute_shell", "execute_python", "bash", "shell", "sh"):
        _read_limit = 50000
    else:
        _read_limit = 8192
    if len(content) <= _read_limit:
        return content
    _head = _read_limit * 3 // 4
    _tail = _read_limit - _head - 60
    return (
        content[:_head]
        + "\n\n[... tool result middle pruned — 完整内容见历史前段或路径文件 ...]\n\n"
        + content[-_tail:]
    )


def _orchestrate_ledger_args(args: Dict[str, Any]) -> str:
    """orchestrate 工具参数 → 账本摘要（含 depends_on 边, 紧凑格式, 调用方封顶 200 字）。

    格式: ``tasks=<id><-<dep1>,<dep2>;<id2>...`` — 2026-10-24 DAG 面板
    (ui/omb DagView) 靠 api/extensions.list_orchestrate 解析 tool_args 重建
    依赖边；落不下这 200 字, 面板就永远画不出边。
    tasks 可能是 JSON 字符串（模型二次编码; tool_registry.validate_arguments
    已对内置路径原地还原, 但 handler 前若仍是字符串这里也容忍还原）。
    """
    tasks = args.get("tasks")
    if isinstance(tasks, str):
        try:
            tasks = json.loads(tasks)
        except (json.JSONDecodeError, ValueError):
            return ""
    if not isinstance(tasks, list):
        return ""
    parts = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or "")
        deps = t.get("depends_on") or []
        if isinstance(deps, str):
            try:
                deps = json.loads(deps)
            except (json.JSONDecodeError, ValueError):
                deps = [d.strip() for d in deps.split(",") if d.strip()]
        deps = [str(d) for d in deps] if isinstance(deps, list) else []
        deps = [d for d in deps if d]
        parts.append(f"{tid}<-{','.join(deps)}" if deps else tid)
    return "tasks=" + ";".join(parts) if parts else ""


def _db_tool_record(
    tool_name: str,
    raw_result_text: str,
    bounded_result_text: str,
    tool_data: Optional[Dict[str, Any]],
) -> tuple:
    """构造 SQLite tool 行 (content, tool_data)。

    - content 用完整正文（DB 层再按 65535 截断），不再只留 500 字；
    - bounded_result_text 里若带 `完整输出已存档: <path>`，把路径写进
      tool_data["full_text_path"]，后续可从 DB 直接找到全文。
    """
    text = str(raw_result_text or "").strip()
    if not text:
        text = f"[{tool_name}] (no output)"
    td = dict(tool_data or {})
    m = re.search(r"完整输出已存档:\s*<([^>]+)>", str(bounded_result_text or ""))
    if m:
        td["full_text_path"] = m.group(1)
    return text, td


# P0-1: 提取失败哨兵 — 让调用方区分"提取失败"和"提取到了空串"。
# router.chat() 在 content 空 + 悬空 tool_call 时返回原始 JSON chunk
# ({"choices":[{"message":{"content":"","tool_calls":[...]}}]})，
# 若原样写进 final_answer 会污染交付物 (2026-09-17 v2_result.txt 坏交付物根因)。
_JSON_EMPTY_REPLY = "\u0000JSON_EMPTY_REPLY"


def _extract_text_from_json(s: str) -> str:
    """从带 tool_calls 的 JSON 回复中提取 content 文本

    P0-1 增强: content 为空但 reasoning_content 非空时返回 reasoning 文本
    (Agnes 思考模型 content 常为空、内容在 reasoning 里，避免回复被吞)；
    两者皆空 → 返回哨兵 _JSON_EMPTY_REPLY（而非空串），让调用方区分"提取失败"。
    """
    try:
        obj = safe_parse_json(s)
        for c in obj.get("choices", []):
            msg = c.get("message", {})
            content = msg.get("content", "")
            if content:
                return content
            reasoning = msg.get("reasoning_content", "")
            if reasoning:
                return reasoning
    except (TypeError, KeyError, IndexError):
        pass
    return _JSON_EMPTY_REPLY


def _extract_reasoning_from_reply(s: Any) -> str:
    """P3 (2026-10-18 体检): 从 LLM JSON 回复里抽 reasoning_content（思考链）。

    chat_stream_compat 把 reasoning_content 序列化进 reply 的 JSON
    ({"choices":[{"message":{"content":...,"reasoning_content":...}}]}),
    本函数只取 reasoning 部分, 供 run_react 落 artifacts/reasoning.md
    (治"为什么这么做"的思考链翻旧账看不到)。

    纯函数 + 永不抛: 非 JSON / 坏 JSON / 非 dict (如工具调用数组) / 无 reasoning
    → 返回空串 (调用方不脑补)。工具调用回复是 '[{"type":"function",...}]' (list),
    safe_parse_json 解析成 list 后 .get 会 AttributeError — 必须显式 isinstance 守卫。
    """
    if not isinstance(s, str) or not s.strip():
        return ""
    try:
        obj = safe_parse_json(s)
        if not isinstance(obj, dict):
            return ""
        for c in obj.get("choices", []):
            reasoning = (c.get("message", {}) or {}).get("reasoning_content", "") or ""
            if reasoning:
                return reasoning
    except (TypeError, KeyError, IndexError, ValueError, AttributeError):
        pass
    return ""


def _is_raw_json_chunk(s: Any) -> bool:
    """P0-1: 判断是否为 router.chat 返回的原始 LLM JSON chunk（content 空 + 悬空 tool_call）。

    这类块形态为 {"choices":[{"message":{"content":"","tool_calls":[...]}}]}。
    直接写进 final_answer / 落盘会污染交付物。只有"content 全空"才拒收；
    content 非空（真实文本）一律放行。
    """
    if not isinstance(s, str):
        return False
    t = s.strip()
    if not t.startswith("{") or '"choices"' not in t:
        return False
    try:
        obj = safe_parse_json(t)
        choices = obj.get("choices", [])
        if not isinstance(choices, list) or not choices:
            return False
        for c in choices:
            msg = c.get("message", {}) if isinstance(c, dict) else {}
            if isinstance(msg, dict) and msg.get("content", ""):
                return False  # 有真实 content，不是悬空块
        return True  # content 全空 → 悬空 raw JSON，拒收
    except Exception:
        return False


# 2026-12-14 现场 b96676a9: 退化工具调用 XML 记号轮末拒收 — 有界催改。
# 模型把工具调用写成 XML 记号塞进 content、解析器 (tool_parser 尝试5) 拿不到
# 可执行调用时, 这段记号不许被轮末收尾当「完整答复」(completed_with_answer)
# 收下。有界催改 ≤ _TOOL_MARKUP_MAX_NUDGES 次 (会话级); 预算用尽放行并打
# _tool_markup_accepted_unparsed 标记 (宁缺勿误杀 — 记号也可能是正文引用示例)。
_TOOL_MARKUP_MAX_NUDGES = 2


def _tool_markup_gate(ctx, text: str, can_retry: bool = True) -> str:
    """退化工具调用 XML 记号门。

    返回:
      "none"   — 文本里没有工具调用记号, 不特殊处理;
      "retry"  — 有记号且预算未尽、可重发: ctx._tool_markup_nudges +1,
                 调用方应带纠正指令重发 LLM;
      "accept" — 有记号但预算已尽 (或不可重发): 放行当普通文本,
                 置 ctx._tool_markup_accepted_unparsed=True (诊断标记, 不改变收尾本身)。
    """
    if not has_tool_call_markup(text):
        return "none"
    _nudges = int(getattr(ctx, "_tool_markup_nudges", 0))
    if can_retry and _nudges < _TOOL_MARKUP_MAX_NUDGES:
        ctx._tool_markup_nudges = _nudges + 1
        return "retry"
    ctx._tool_markup_accepted_unparsed = True
    return "accept"


def _summary_timeout_for(router) -> int:
    """P1-3C: 总结兜底调用的自适应超时（可单测/可实测）。

    后端不可用或连续失败 ≥2 → 15s 短超时一次即弃（直接落 tool_results 兜底），
    不空转 3 次退避（~150s+）；正常路径 30s。
    抽成模块级函数后回归测试可构造假 router 直接断言，不再埋在 run_react 里。
    """
    timeout = 30
    try:
        bnd = getattr(router, "backend", None)
        if bnd is not None and (
            getattr(bnd, "is_available", lambda: True)() is False
            or getattr(bnd, "_consecutive_failures", 0) >= 2
        ):
            timeout = 15
    except Exception:
        timeout = 30
    return timeout


def _final_answer_guard(text: Any) -> str:
    """P0-1: final_answer 候选的原始块/哨兵守卫。

    拒收 raw JSON chunk（content 空 + 悬空 tool_call）和提取失败哨兵；
    返回空串表示拒收。非 JSON 文本原样放行。
    2026-12-19 (0fa9f012 根因②): 拒收 LLM 全后端不可用时 chat_stream_compat
    兜底的 `[LLM_MOCK] 系统正在处理您的请求...` 占位 — 旧实现让它在超时后
    溜进 final_answer/assistant 落账, 用户看到的就是占位句, 且外层循环误判
    完成。占位句是"没拿到真实回复"的信号, 必须拒收走兜底链。
    """
    if text is None:
        return ""
    t = text if isinstance(text, str) else str(text)
    if t == _JSON_EMPTY_REPLY:
        return ""
    if _is_raw_json_chunk(t):
        return ""
    # 占位句整段拒收（前缀命中即整段无效, 与 _is_mock_reply 双判语义一致）
    if t.lstrip().startswith("[LLM_MOCK]"):
        return ""
    return t


def _strip_empty_reply_sentinel(text: Any) -> Any:
    """把提取失败哨兵 `\\u0000JSON_EMPTY_REPLY` 从文本里剔除（2026-11-05 批 4 修⑬）。

    `_final_answer_guard` 只做**全等**判定 —— 哨兵一旦被拼接（后续又补了交付物
    说明、或 answer_card 把两段拼起来）就漏网，原样进入 answer_display /
    落盘会话 JSON / 编排下游 ctx。现场 run 1793803589 的 chess_render:
    `metadata.answer_display` 开头就是 `\\u0000JSON_EMPTY_REPLY`。

    语义: 子串剔除；清完只剩空白 → 返回空串（等同"没有答复"）。
    非字符串原样返回（调用方按原类型处理）。
    """
    if not isinstance(text, str):
        return text
    if _JSON_EMPTY_REPLY not in text:
        return text
    cleaned = text.replace(_JSON_EMPTY_REPLY, "")
    return cleaned.lstrip("\n\r").rstrip() if cleaned.strip() else ""


def _safe_extract(text: Any, fallback: str = "") -> str:
    """P0-1: 安全的 JSON 块文本提取。

    raw JSON 块且 content/reasoning 非空 → 返回提取到的文本；
    否则（哨兵/raw chunk/非 JSON/解析失败）返回 fallback。
    用于那些"只想拿到纯文本"的调用点，避免把原始块/哨兵当成文本传播。
    """
    raw = text if isinstance(text, str) else ""
    if not raw:
        return fallback
    if raw.lstrip().startswith("{"):
        extracted = _extract_text_from_json(raw)
        if extracted and not _is_raw_json_chunk(extracted):
            return extracted
        return fallback
    return raw


# ── 中间态声明检测（最小止血: 防 "Let me check..." 被当最终答案）──
# 真实测试: open-design 空转 9 轮后, LLM 最后一句 "Let me check existing report
# files on the desktop and in the project to determine what's already done."
# 是"宣布下一步但没做"的进行时声明, 却被 agent_declared_complete 分支当
# final_answer 放行了。这类文本开头是动作动词(检查/确认/继续/先...), 结尾没有
# 交付物完成信号(已生成/已写入/✅/report saved)。
_INTERIM_PREFIX_RE = re.compile(
    r"^\s*(?:"
    # 英文: "Let me <动作动词>" / "I will <动作>" / "I'm going to" / "I need to"
    r"let me (?:check|look|verify|see|find|scan|read|run|try|start|continue|confirm|investigate|explore|search|test|wait|generate|write|create|build|proceed)"
    r"|i will (?:check|verify|look|find|read|scan|run|try|start|continue|confirm|investigate|explore|search|test)"
    r"|i'm going to|I'll|I need to|I'm about to"
    # 中文: 进行时/宣布下一步
    r"|接下来|现在我|让我先|让我检查|让我看看|让我确认|让我继续|我需要|我准备|我正在|我先|首先我|然后我|第一步|稍后|等一下|我来"
    r")",
    re.IGNORECASE,
)
# 交付物完成信号 — 命中任一即视为"已有实质产出", 不当中间态
_DELIVERY_DONE_RE = re.compile(
    r"(?:已生成|已写入|已完成|已保存|已分析|已审查|已整理|已梳理|已探查|已确认"
    r"|report saved|written to|generated|saved to|✅|交付|已输出|已创建)",
    re.IGNORECASE,
)
# P0-done化 (2026-10-18 体检): 纯确认词判定 — LLM 最后一句若只是
# "done"/"ok"/"完成" 等无任何信息量的确认词, 不当 final_answer 落盘
# (实测 45% 会话 final_answer.md 只剩 "done" 两个字)。命中 → 保持
# final_answer 为空, 交收尾兜底链 (工具结果提取 / LLM 总结) 产出真答案。
# 与 _DELIVERY_DONE_RE 互斥: 带完成信号 (✅/已写入/路径) 的实质短答案不命中。
_TRIVIAL_CONFIRM_RE = re.compile(
    r"^(?:done|ok|okay|yes|no|完成|搞定|好的|好|是|否|done\.)\s*$",
    re.IGNORECASE,
)


# 2026-11-25 P0: trivial prompt 短路 — 短 prompt + 无工具意图 + 无文件引用 →
# 跳过 17 次工具循环（"你好，请只回复 OK" 烧 30s 的根因），直接单轮 LLM 回。
# 判据三条件（缺一不可，防误伤真任务）：
#   ① prompt 长度 ≤ 30 字（中文）或 ≤ 80 字符（ASCII）
#   ② 不含工具意图词（读取/运行/创建/写/查/搜/改/修/实现/开发/生成/测试/
#      read/write/run/create/fix/implement/test/build/deploy/execute；
#      2026-11-29 补 帮我/打开/注册/登录/点击/下载/浏览/提交 ——「使用浏览器帮我
#      打开X注册Y」这类短任务曾是漏网之鱼，被当闲聊短成单轮没收工具）
#   ③ 不含文件路径引用（~/ / .py / .md / .html / .js / .ts / /Users/ / /tmp/）
# 回滚：XIAOLEI_TRIVIAL_SHORTCUT=0 关闭（默认开）。
_TRIVIAL_INTENT_RE = re.compile(
    r"(?:读取|运行|创建|写入|写|查|搜|改|修|实现|开发|生成|测试|验证|部署|"
    r"read|write|run|create|fix|implement|test|build|deploy|execute|"
    r"查看|搜索|编辑|删除|移动|复制|安装|配置|启动|停止|重启|清理|"
    r"帮我|打开|注册|登录|点击|下载|浏览|提交)",
    re.IGNORECASE,
)
_TRIVIAL_PATH_RE = re.compile(
    r"(?:~[/\.]|~/|\.py\b|\.md\b|\.html\b|\.js\b|\.ts\b|\.json\b|"
    r"/Users/|/tmp/|/home/|C:\\\\|\\\\)",
    re.IGNORECASE,
)


def _is_trivial_prompt(task_description: Any) -> bool:
    """P0: trivial prompt 短路判据（2026-11-25）。

    三条件全真才短路：短 + 无工具意图 + 无文件引用。
    回滚 XIAOLEI_TRIVIAL_SHORTCUT=0。
    """
    import os

    if os.environ.get("XIAOLEI_TRIVIAL_SHORTCUT", "1") in ("0", "off", "false"):
        return False
    _td = str(task_description or "").strip()
    if not _td:
        return False
    # 条件 ①：长度
    _has_cjk = any("\u4e00" <= c <= "\u9fff" for c in _td)
    if _has_cjk:
        if len(_td) > 30:
            return False
    else:
        if len(_td) > 80:
            return False
    # 条件 ②：无工具意图
    if _TRIVIAL_INTENT_RE.search(_td):
        return False
    # 条件 ③：无文件路径
    if _TRIVIAL_PATH_RE.search(_td):
        return False
    return True


def _is_interim_statement(text: Any) -> bool:
    """final_answer 候选是否为"中间态/进行时"声明（宣布要做什么但还没做完）。

    规则: 开头命中动作动词前缀（Let me check / 接下来 / 让我先 / 我需要 …）
    且 正文不含任何交付物完成信号（已生成 / ✅ / report saved …）→ 判为中间态。
    用于 agent_declared_complete 分支: 这类文本拒收为最终答案, 留空交给
    后续 tool_results LLM 总结兜底产出真实答案。
    """
    if not text:
        return False
    t = text.strip()
    if not _INTERIM_PREFIX_RE.match(t):
        return False
    if _DELIVERY_DONE_RE.search(t):
        return False
    return True


# ── 刀 3 (2026-10-11, 对齐 OpenCode "文字答案 = 完成"): 实质文字答案判定 ──
# 治"只探不写"根因: 产出型任务原死磕"必须 write_file 落盘", LLM 探查够了只给
# 文字答案时被判"没完成" → 逼它一直写文件 → 空转。放宽: 有实质文字答案(≥阈值
# 且非中间态/非空话) 也算完成, 与写文件取或。空话/中间态仍拒收 (防 LLM 糊弄)。
_SUBSTANTIVE_ANSWER_MIN_CHARS = 150  # 实质答案最低字数 (防 "分析完成" 一类空话)

# 中间件强杀提示 (中间退出可见性, 2026-09-20)。抽成常量供两处共用:
# 收尾追加 (run_react 尾部) + 验证门弹窗态剔除 (见 _attach_verification_blocked)。
_MIDDLEWARE_KILL_HINT = (
    '\n\n⚠️ 本次任务被中途强制终止（进度快照已保存）。运行 "xiaolei -c" 可接着继续。'
)


def _desktop_result_file_enabled() -> bool:
    """收尾答复是否落盘 ~/Desktop/v2_result.txt（2026-12-13 用户拍板：默认关）。

    旧行为每轮收尾都覆盖写同一个桌面文件 —— 只剩最后一个，主会话与
    各收尾互抢（2026-11-02 现场 3 次 "Saved result to" 同文件），用户
    想回看每一步结果根本不可能。改为默认把完整答复直接打进 CLI 执行
    日志（每轮各占一段，天然不互相覆盖），不落桌面文件。

    回滚：`XIAOLEI_DESKTOP_RESULT=1`（或 true/yes/on）→ 恢复旧落盘行为。
    单一来源：`chat_handler._clip_for_screen` 的尾部提示语也读同一个开关。
    """
    return str(os.environ.get("XIAOLEI_DESKTOP_RESULT", "")).strip().lower() in (
        "1", "true", "yes", "on")


def _print_final_answer_to_log(answer: str) -> None:
    """把完整收尾答复打进执行日志（替代桌面文件落盘，2026-12-13 用户拍板）。

    带分隔线 + 字数，多轮外层循环时每一轮的产物各占一段，回看日志即
    见「每一步的结果」。ANSI 配色与既有 `◇ Saved result to` 同款。
    """
    bar = "━" * 44
    n = len(str(answer))
    print(f"    \033[32m◇ \033[0m\033[2m完整答复（{n} 字）→ 已打进执行日志：\033[0m")
    print(f"    \033[2m{bar}\033[0m")
    print(str(answer))
    print(f"    \033[2m{bar}\033[0m")


def _save_final_answer_to_desktop(ctx, desktop_dir: str = "") -> str:
    """final_answer 收尾处置（>=50字）— 唯一处置点（Ponytail/P0-1.C 语义）。

    2026-11-02 抽出为独立函数（回归守卫 tests/regress/
    test_regress_workflow_node_no_desktop_result.py）：

    - 子代理（ctx._is_subagent）→ 不写（原语义）。
    - 编排（workflow）节点 → 不写（exec_context.is_workflow_node()，原语义：
      一次编排 3 个节点各覆盖写一次 ~/Desktop/v2_result.txt，还盖掉主会话
      上一次结果；节点输出仍原样返回 JS 桥，只是不落桌面）。
    - btw 执行会话（exec_context.is_btw_session()，2026-11-18 现场定案:
      btw 是插话不是任务 — 结论回流侧栏就够了，不该碰桌面；旧实现走
      「主代理」分支跟主会话抢同一个 v2_result.txt，真机现场两条
      "Saved result to" 互相覆盖，主会话收的尾被 btw 会话盖掉）。
    - P0-1.C 拒收防线保留：raw JSON chunk（content 空 + 悬空 tool_call）
      拒写 v2_result.txt，改写 v2_result_rejected.txt 留排障块 + 清掉
      ctx.final_answer（防坏答案流入 return dict → 终端）。

    2026-12-13 起默认态 = 日志模式（`_desktop_result_file_enabled()` 关）：
    不写任何桌面文件，完整答复打进 CLI 执行日志（每轮一段，不互相覆盖）；
    P0-1.C 拒收仍生效（拒收 = WARN 留痕 + 清 ctx.final_answer，不落盘）。
    `XIAOLEI_DESKTOP_RESULT=1` 回滚旧行为：写 v2_result.txt（拒收写
    v2_result_rejected.txt 留排障块 + 清 ctx.final_answer）。
    返回实际写出的路径（未写 = ""，日志模式恒 ""）。
    """
    if ctx._is_subagent:
        return ""
    from core.multi_agent_v2.orchestration.exec_context import (
        is_btw_session,
        is_workflow_node,
    )

    if is_workflow_node():
        logger.info(
            "workflow 节点收尾: 跳过桌面 v2_result.txt 落盘 "
            "(节点输出原样返回 JS 桥, 避免一次编排多次互相覆盖)"
        )
        return ""
    if is_btw_session():
        logger.info(
            "btw 执行会话收尾: 跳过桌面 v2_result.txt 落盘 "
            "(btw 是插话不是任务, 结论回流侧栏即可, 不跟主会话抢桌面文件)"
        )
        return ""
    # 2026-11-22: 规划模式（T0 档位 = /plan 效果）本轮产物是 plans/<sid>.md，
    # 不是桌面答复 — 跳过 v2_result.txt 落盘（同子代理/编排/btw 的跳过口径）。
    # 真机 session 1a934101 规划轮仍写 v2_result.txt，与"只写计划"语义不符。
    if bool(getattr(ctx, "plan_only_mode", False)):
        logger.info("规划模式: 跳过桌面 v2_result.txt 落盘 (产物是 plans/<sid>.md)")
        return ""
    _g = _final_answer_guard(ctx.final_answer)
    if not _desktop_result_file_enabled():
        # 2026-12-13 用户拍板: 默认不再写桌面文件（v2_result.txt 每轮覆盖、
        # 多个收尾互抢同一文件）；完整答复改打进 CLI 执行日志，每轮各占
        # 一段不互相覆盖，回看日志即见每一步结果。
        if not _g:
            # P0-1.C 拒收防线不变：raw JSON chunk（content 空 + 悬空
            # tool_call）拒收；日志模式不落桌面排障文件，WARN 留痕 +
            # 清掉 ctx.final_answer（防坏答案流入 return dict → 终端）。
            logger.warning(
                "P0-1: final_answer 疑似原始 LLM JSON chunk（悬空 tool_call），"
                "拒收（日志模式不落桌面排障文件）(前120=%s)",
                str(ctx.final_answer)[:120],
            )
            ctx.final_answer = ""
            return ""
        _print_final_answer_to_log(_g)
        return ""
    _desktop = desktop_dir or os.path.expanduser("~/Desktop")
    if not _g:
        _rej = os.path.join(_desktop, "v2_result_rejected.txt")
        try:
            with open(_rej, "w", encoding="utf-8") as _f:
                _f.write(ctx.final_answer)
            logger.warning(
                "P0-1: final_answer 疑似原始 LLM JSON chunk（悬空 tool_call），"
                "拒写 v2_result.txt，已保留原始块 → %s (前120=%s)",
                _rej,
                str(ctx.final_answer)[:120],
            )
        except Exception:
            pass
        # P0-1 主修: 拒收必须同步清掉 ctx.final_answer —— 否则原始 chunk 继续
        # 流向 return dict["answer"] → WorkAgent.output → CLI 打印，终端又喷
        # 一坨 {"choices":...}。清掉后走下方 tool_results 兜底产出真实答案。
        ctx.final_answer = ""
        return ""
    _path = os.path.join(_desktop, "v2_result.txt")
    try:
        os.makedirs(_desktop, exist_ok=True)
        with open(_path, "w", encoding="utf-8") as _f:
            _f.write(_g)
        print(f"    \033[32m◇ \033[0m\033[2mSaved result to \033[0m{_path}")
        return _path
    except Exception:
        return ""


def _has_substantive_answer(text: Any) -> bool:
    """刀 3: 最终文字答案是否"实质" (≥150 字 + 非中间态声明 + 非纯进行时)。

    对齐 OpenCode agent.go:300 "无 tool_call = 完成" — 但加质量门防 LLM 用
    1 句话糊弄。中间态 (Let me check / 接下来 / 让我先…) 和过短文本不算实质。
    永不抛。
    """
    try:
        t = str(text or "").strip()
        if len(t) < _SUBSTANTIVE_ANSWER_MIN_CHARS:
            return False
        if _is_interim_statement(t):
            return False
        return True
    except Exception:
        return False


# ── P2-1 分析覆盖率契约 (2026-10-22) ─────────────────────────────────────────
# 事故: 用户要"分析 dive-into-llms 的 11 章", 最终交付物只有 3 章正文
# (`/Users/Admin/Desktop/dive-into-llms_analysis.md`, 73 行): 目录表格列了 11 章,
# "各章核心内容"只写到第 3 章, 第 4–11 章被"难度分层"一句话带过。旧完成门只校验
# "有文件/有引用", 没有"章节覆盖率"概念 → 3/11 被当成 deliverable_complete。
#
# 契约: 分析型任务明确要求 N 章时, 报告里至少 80% 的章节要有**实质正文**
# (≥60 个非空白字符); 不足则先 nudge 一次补读/补齐, 第二次仍不足则诚实降级
# (答案里写"覆盖提示", exit_reason=completed_with_coverage_warning, 可 -c 续接)。
# 显式声明"只覆盖第1-3章/未分析"的报告不拦 — 那是诚实范围, 不是拿标题冒充覆盖。
_COVERAGE_HEADING_RE = re.compile(
    r"^#{1,6}\s*(?:第\s*(\d+)\s*章|chapters?\s*(\d+)|(\d+)\s*[.、]\s*)",
    re.I | re.M,
)
# 2026-11-23 (cfe4a154 杭州报告): 交付物是 HTML, 章节用 `<h2>一、预算总览</h2>`
# 中文数字编号 — 旧 `_COVERAGE_HEADING_RE` 只认 markdown 行首 `第N章`, 六章齐全的
# HTML 永远 0/N。
# ① 行内 `第N章`: markdown 非行首位置 (如 `### 第三章 详解`) 与 HTML h 标签内。
# ② HTML `<h1~h6>` 行内**中文数字**章节 (一、二、三 / 第一 章 / 第一章)。
_CN_CHAPTER_NUM = r"[一二三四五六七八九十百\d]+"
_COVERAGE_HEADING_INLINE_RE = re.compile(
    rf"(?:<h[1-6][^>]*>|^#{{1,6}}\s*)\s*第\s*({_CN_CHAPTER_NUM})\s*章",
    re.I | re.M,
)
_HTML_CN_HEADING_RE = re.compile(
    rf"<h[1-6][^>]*>\s*(?:第)?([一二三四五六七八九十百]+)\s*章?\s*[.、]",
    re.I,
)
_COVERAGE_MIN_SECTION_CHARS = 60
_COVERAGE_HONEST_SCOPE_RE = re.compile(
    r"(只|仅)(分析|覆盖|包含|讨论)|未分析|未覆盖|不在本报告范围|超出本次范围"
    r"|out\s+of\s+scope|not\s+analy[sz]ed",
    re.I,
)


def _expected_chapter_count(task: str) -> int:
    """从任务里解析要求覆盖的章节数 (显式范围优先, 再退单个数字)。"""
    t = str(task or "")
    m = re.search(
        r"(?:chapters?|第)\s*(\d+)\s*(?:章)?\s*[-–~—到至]\s*(?:第)?\s*(\d+)\s*(?:章)?",
        t,
        re.I,
    )
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if 0 < a <= b <= 100:
            return b - a + 1
    m = re.search(
        r"(\d+)\s*(?:章|个\s*(?:章节|chapters?|notebook)|chapters?)",
        t,
        re.I,
    )
    if m:
        n = int(m.group(1))
        if 0 < n <= 100:
            return n
    return 0


def _is_coverage_task(task: str) -> bool:
    t = str(task or "")
    if not t or not re.search(r"章|chapters?", t, re.I):
        return False
    # 2026-11-23 杭州报告现场 (cfe4a154): 规划文件"已有 6 章：①…⑥…"被
    # plan_gate 拼进任务描述, 旧口径 `报告|…` 宽泛语境词 + 任意 `N章` 就点亮
    # → 六章齐全的 HTML 交付物判 0/6 误降级。收紧: "N章"必须带**分析性动词**
    # (分析/解读/总结/梳理/讲解/逐章…); 纯 `报告` 字样 (写报告/补齐报告) 不算,
    # 因为 "报告" 同时出现在写报告任务与规划转述里, 无区分度。
    if not re.search(
        r"分析|解读|总结|梳理|讲解|评述|评析|概述|提炼|拆解|归纳"
        r"|逐章|每章|全部章节|所有章节"
        r"|analy[sz]e|analysis|review|summari[sz]e|break\s*down",
        t,
        re.I,
    ):
        return False
    return _expected_chapter_count(t) >= 2 or bool(
        re.search(r"每章|逐章|全部章节|所有章节|each\s+chapter", t, re.I)
    )


def _chapter_section_lengths(text: str) -> Dict[int, int]:
    """每个 `第N章` / `Chapter N` 标题下最长正文的非空白字符数 (TOC 去重取最大)。

    2026-11-23 起认三种编号形态: markdown 行首 `第N章`、标题行内 `第N章`
    (含 HTML h 标签)、HTML `<hN>一、` 中文数字章节 (一/二/三…)。
    """
    body = str(text or "")
    # ── 形态 1: 原有 markdown 行首 `第N章` / `Chapter N` / `N.、` ──
    matches = list(_COVERAGE_HEADING_RE.finditer(body))
    lengths: Dict[int, int] = {}
    for i, m in enumerate(matches):
        num = next((int(g) for g in m.groups() if g), 0)
        if num <= 0 or num > 100:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        section = body[m.end() : end]
        n = len(re.sub(r"\s+", "", section))
        lengths[num] = max(lengths.get(num, 0), n)
    # ── 形态 2: 标题行内 `第N章` (markdown 非行首 + HTML h 标签内) ──
    inline_matches = list(_COVERAGE_HEADING_INLINE_RE.finditer(body))
    for i, m in enumerate(inline_matches):
        num = _cn_numeral_to_int(m.group(1))
        if num <= 0 or num > 100:
            continue
        end = (
            inline_matches[i + 1].start() if i + 1 < len(inline_matches) else len(body)
        )
        n = len(re.sub(r"\s+", "", body[m.end() : end]))
        lengths[num] = max(lengths.get(num, 0), n)
    # ── 形态 3: HTML 标题行内中文数字 + 顿号 (一、二、三…) ──
    cn_matches = list(_HTML_CN_HEADING_RE.finditer(body))
    for i, m in enumerate(cn_matches):
        num = _cn_numeral_to_int(m.group(1))
        if num <= 0 or num > 100:
            continue
        end = cn_matches[i + 1].start() if i + 1 < len(cn_matches) else len(body)
        n = len(re.sub(r"\s+", "", body[m.end() : end]))
        lengths[num] = max(lengths.get(num, 0), n)
    return lengths


_CN_NUMERAL_MAP = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def _cn_numeral_to_int(s: str) -> int:
    """章节编号 → int: 阿拉伯数字直转; 中文数字 (十/十一/二十/二十一…) 换算。
    超 100 或含未识别字符 → 0 (不认)。"""
    s = str(s or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s) if int(s) <= 100 else 0
    total, cur = 0, 0
    for ch in s:
        if ch not in _CN_NUMERAL_MAP:
            return 0
        v = _CN_NUMERAL_MAP[ch]
        if v == 10:
            cur = cur * 10 if cur else 10
            total += cur
            cur = 0
        else:
            cur += v
    total += cur
    return total if total <= 100 else 0


def _analysis_coverage_status(text: str, task: str) -> tuple[bool, str]:
    """(是否达标, 缺口说明) — 纯函数, 不碰磁盘。"""
    if not _is_coverage_task(task):
        return True, ""
    expected = _expected_chapter_count(task)
    if expected < 2:
        return True, ""
    body = str(text or "")
    if not body.strip():
        return True, ""  # 空正文交给零交付/实质答案门, 不在这里重复报
    if _COVERAGE_HONEST_SCOPE_RE.search(body):
        return True, ""  # 显式声明只覆盖一部分 — 诚实范围, 不拦
    lengths = _chapter_section_lengths(body)
    present = sorted(
        n for n, ln in lengths.items() if ln >= _COVERAGE_MIN_SECTION_CHARS
    )
    if len(present) >= expected:
        return True, ""
    # 80% 阈值: 11 章至少 9 章有正文; 6 章至少 5 章。
    if len(present) >= max(1, int(round(expected * 0.8))):
        return True, ""
    missing = [n for n in range(1, expected + 1) if n not in present]
    detail = (
        f"报告只覆盖 {len(present)}/{expected} 章"
        + (f"（缺第 {', '.join(map(str, missing))} 章正文）" if missing else "")
        + "。请补读缺失章节的 notebook/README 并补齐正文，"
        "或在标题明确标注'未分析'并说明原因；不要用目录/标题冒充覆盖。"
    )
    return False, detail


_SECTION_MARK_RE = re.compile(r"<!--\s*section\s*:\s*([^>]*?)\s*-->", re.I)
_HTML_COMMENT_STRIP_RE = re.compile(r"<!--.*?-->", re.S)


def _has_unfilled_sections(text: str) -> bool:
    """报告里是否还有**空**的 `<!-- SECTION: ... -->` 占位符。

    只认"注释后面没有实质内容"的 section；已填内容但仍保留注释锚点的报告
    不算骨架（否则会把完整报告误判成未完成）。
    """
    body = str(text or "")
    matches = list(_SECTION_MARK_RE.finditer(body))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        chunk = _HTML_COMMENT_STRIP_RE.sub("", body[m.end() : end])
        # 去掉 Markdown 标题/表格/空白，剩下的才算正文
        chunk = re.sub(r"[\s#|:\-]+", "", chunk)
        if len(chunk) < 20:
            return True
    return False


def _deliverable_verified_after_write(actual_text: str, qa_passed: bool) -> bool:
    """写后交付物是否可算"已验证"；有未填充 SECTION 的骨架不算。"""
    return bool(qa_passed and not _has_unfilled_sections(actual_text))


# 2026-10-25: "写完了" 与 "跑过了" 必须分开。现场 (session d1ee0208) 改完
# pipeline.py 一次没执行, 只用 sed/cat 复核了 8 遍代码, 系统仍打印
# "✅ 交付物已生成并验证" —— 静态检查通过 ≠ 运行通过。收尾文案必须如实。
_PROBE_CMD_RE = re.compile(
    r"^\s*(?:cd\s+[^&;]+&&\s*)*"
    r"(cat|sed|grep|head|tail|ls|wc|find|diff|echo|awk|cut|sort|uniq|file|stat|pwd)\b"
)
_RUN_CMD_RE = re.compile(
    r"(?:^|[\s;&|(])(python3?|pytest|npm|npx|node|bash|sh|make|go|cargo|java|verify)(?:\s|$)"
)


def _has_run_after_last_write(ctx) -> bool:
    """最后一次写文件之后, 有没有真正执行过东西 (而不是又读了一遍代码)。"""
    trs = list(getattr(ctx, "tool_results", None) or [])
    last_write = -1
    for i, r in enumerate(trs):
        tc = (r or {}).get("tool_call", {}) or {}
        if tc.get("name") in ("write_file", "edit_file") and (r or {}).get("success"):
            last_write = i
    if last_write < 0:
        return False
    for r in trs[last_write + 1 :]:
        r = r or {}
        tc = r.get("tool_call", {}) or {}
        name = tc.get("name", "")
        if name not in ("execute_shell", "execute_python") or not r.get("success"):
            continue
        # 2026-11-09 事实回执: "跑过"必须是真跑绿 —— 本地 shell 返回非 0 时
        # 工具层 success 仍是 True, 旧实现会把它当验收证据 (回执未知时保持旧口径)。
        try:
            from core.multi_agent_v2.tools.fact_receipt import (
                did_pass as _fact_did_pass,
            )

            if _fact_did_pass(r) is False:
                continue
        except Exception:
            pass
        args = tc.get("arguments", {}) or {}
        cmd = str(args.get("command") or args.get("code") or "")
        if name == "execute_python":
            return True
        if "ast.parse" in cmd or "py_compile" in cmd:
            continue  # 语法检查不算"跑过"
        if _PROBE_CMD_RE.match(cmd):
            continue  # 只读探查 (cat/sed/grep...) 不算"跑过"
        if _RUN_CMD_RE.search(cmd):
            return True
    return False


# 只有"可执行产物"才谈得上"跑一遍"。报告(.md/.html/.txt)的验收就是静态检查,
# 不能拿运行要求去卡它 —— 否则会把 2026-10-16 "刹不住脚"修复倒退回去。
_CODE_ARTIFACT_RE = re.compile(
    r"\.(py|js|mjs|cjs|ts|tsx|jsx|sh|bash|zsh|go|rs|java|rb|php|lua|pl|swift|kt|kts"
    r"|c|cc|cpp|cxx|h|hpp|cs|scala|r|jl)$",
    re.I,
)


def _is_code_artifact(path) -> bool:
    """交付物是不是"能运行的代码"(才需要运行证据)。"""
    return bool(_CODE_ARTIFACT_RE.search(str(path or "").strip()))


_COVERAGE_PATH_RE = re.compile(r"(/[^\s\"'<>|]+\.(?:md|markdown|html?|txt))", re.I)


def _tool_report_paths(result) -> list:
    """收集一条工具结果里可能指向报告的文件路径 + 工具优先级 (不读盘)。"""
    tc = result.get("tool_call") or {}
    name = str(tc.get("name") or "")
    args = tc.get("arguments") or {}
    found = []

    def _add(path, prio):
        p = str(path or "").strip().strip("\"'")
        if p:
            found.append((p, prio))

    if name in ("write_file", "edit_file"):
        _add(args.get("path") or args.get("file_path"), 3)
    elif name == "read_file":
        _add(args.get("path") or args.get("file_path"), 2)
    # execute_shell 的 command / orchestrate 的 tasks 里也会带报告路径。
    for m in _COVERAGE_PATH_RE.finditer(str(args)):
        _add(m.group(1), 1)
    for m in _COVERAGE_PATH_RE.finditer(str(result.get("result") or "")):
        _add(m.group(1), 0)
    return found


def _latest_report_text(ctx) -> str:
    """取最近落盘/读取的报告正文。

    2026-10-22 复跑: 主代理把写文件委托给子代理, 自己只调了 execute_shell
    (顶部插入总览) + read_file; 旧实现只认 write_file/edit_file → 覆盖率门
    把 11/11 的报告误判成 0/11, 反复"诚实降级"。现按 (mtime, 工具优先级)
    在所有候选路径里取最新文件: 报告刚被写/改, mtime 必然新于源码 README。
    """
    ranked = {}
    for r in reversed(getattr(ctx, "tool_results", None) or []):
        try:
            if not r.get("success"):
                continue
            for path, prio in _tool_report_paths(r):
                path = os.path.expanduser(path)
                if not os.path.isfile(path):
                    continue
                if os.path.getsize(path) > 2_000_000:
                    continue
                key = os.path.realpath(path)
                stamp = (os.path.getmtime(path), prio)
                if key not in ranked or stamp > ranked[key][0]:
                    ranked[key] = (stamp, path)
        except Exception:
            continue
    for _, path in sorted(ranked.values(), key=lambda x: x[0], reverse=True):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            if text.strip():
                return text
        except Exception:
            continue
    cands = [
        str(getattr(ctx, attr, "") or "")
        for attr in ("final_answer", "_agent_complete_reason", "_pending_reply")
    ]
    return max(cands, key=len) if cands else ""


def _coverage_gate_block(ctx) -> tuple[bool, str]:
    """完成门里的覆盖率检查 — 第一次 nudge, 第二次诚实降级。"""
    task = str(getattr(ctx, "task_description", "") or "")
    if not _is_coverage_task(task):
        return False, ""
    ok, detail = _analysis_coverage_status(_latest_report_text(ctx), task)
    if ok:
        return False, ""
    nudge_count = int(getattr(ctx, "_coverage_nudges", 0) or 0)
    if nudge_count >= 1:
        prev = str(getattr(ctx, "final_answer", "") or "").rstrip()
        note = f"\n\n⚠️ 覆盖提示：{detail}"
        ctx.final_answer = (prev + note) if prev else ("⚠️ 未能完成全量覆盖。" + note)
        ctx.exit_reason = "completed_with_coverage_warning"
        try:
            ctx.warnings = list(getattr(ctx, "warnings", None) or []) + [detail]
        except Exception:
            pass
        logger.warning(f"分析覆盖仍不完整，诚实降级收尾: {detail[:160]}")
        return False, "coverage_warning"
    ctx._coverage_nudges = nudge_count + 1
    ctx.forced_instructions = "⚠️ " + detail
    ctx.exit_reason = "analysis_coverage_incomplete"
    logger.info(f"分析覆盖不足，拒收并要求补齐: {detail[:160]}")
    return True, "analysis_coverage_incomplete"


def _agent_cannot_write(ctx) -> bool:
    """本 agent 类型是否**被禁用写文件**（explore / analyze / orchestrator 都是）。

    2026-10-22 mini6 根因: 主代理把"分析 gateway 目录 + 用 write_file 写到
    /tmp/gateway_analysis6.md"整包派给 `explore` 子代理, 而 explore 的
    `disallowed` 里就有 `write_file`。于是同一条死路走两遍:
      · 第一版: 子代理声明完成 + 1890 字正文 → Stall guard 注入"立刻 write_file"
        → 它做不到 → 每轮 LLM 70~120s → 硬超时 900s;
      · 第二版: P0-3 续轮逼它写交付物 → 它只能重读同一批文件
        → Layer 6a 判"5 次相同调用"硬杀, answer 为空;
      · 主代理最后自己读 4 个文件重写一遍 (整场 1492s)。
    "交付物缺失"对只读 agent 是**不可满足**的门: 逼续轮必然变成重读循环。
    所以这类运行改判"实质正文即完成", 落盘由 spawn 代笔
    (`_materializable_report_text` + `deliverable_materialized`)。永不抛。
    """
    try:
        if "write_file" in (getattr(ctx, "disallowed_tools", None) or []):
            return True
        _tools = getattr(ctx, "_filtered_tools", None)
        if _tools:
            return not any(getattr(t, "name", "") == "write_file" for t in _tools)
        _defs = getattr(ctx, "tool_defs", None) or []
        if _defs:
            return not any(
                isinstance(d, dict) and d.get("name") == "write_file" for d in _defs
            )
    except Exception:
        pass
    return False


def _readonly_answer_ready(ctx, text) -> bool:
    """只读分析型子代理的"正文即完成"判据（2026-10-23 真实评测根因）。

    现场：两个 `analyze` 子代理各读完 9 个文件，产出 3.3k~5.2k 字完整分析，
    但从未调用 `update_goal(complete)`；旧 `_declared_answer_without_file` 只认
    显式完成声明 → 继续空转到 Layer 1/Stall guard 判死，正文被扔掉。

    判据（全部成立才放行，防"读都没读就长篇糊弄"）：
      · 子代理（主代理不适用）；
      · agent 类型禁用写文件（explore/analyze）；
      · 正文 ≥150 字且不是"接下来我…"中间态；
      · 至少有一次成功的只读证据采集（read_file / search_files / execute_shell）。
    """
    try:
        if not getattr(ctx, "_is_subagent", False):
            return False
        if not _agent_cannot_write(ctx):
            return False
        if not _has_substantive_answer(text):
            return False
        for r in getattr(ctx, "tool_results", None) or []:
            if not (r or {}).get("success"):
                continue
            _name = ((r or {}).get("tool_call", {}) or {}).get("name", "")
            if _name in ("read_file", "search_files", "execute_shell"):
                return True
        return False
    except Exception:
        return False


def _readonly_collect_evidence_ok(ctx) -> bool:
    """只读代理是否有成功的只读采集证据（read_file / search_files / execute_shell）。

    供完成门"薄声明 nudge"用: 没读过任何东西就没资格要"输出完整正文"的机会。
    """
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        _name = ((r or {}).get("tool_call", {}) or {}).get("name", "")
        if _name in ("read_file", "search_files", "execute_shell"):
            return True
    return False


def _text_answer_acceptable(ctx, text) -> bool:
    """产出型任务"没写文件也能收尾"的判据（两处续轮门共用）。

    = 有实质正文（≥150 字、非中间态）且满足其一：
      · LLM 已主动 `update_goal(complete)`（刀 3 语义）；或
      · 这个 agent **根本写不了文件**（explore/analyze/orchestrator）——
        "交付物缺失"对它不可满足，逼续轮只会变成重读循环（mini6）。
    """
    # 2026-12-19 (0fa9f012 根因②): LLM 全后端不可用的 `[LLM_MOCK]` 占位句
    # 不是实质答案 — 它只是"没拿到真实回复"的信号。旧代码把占位句当正文
    # 收下 (completed_with_answer), 外层循环误判任务完成。一律拒收。
    if _is_mock_reply(text):
        return False
    return _has_substantive_answer(text) and (
        bool(getattr(ctx, "_agent_declared_complete", False))
        or _agent_cannot_write(ctx)
    )


def _deliverable_chase_line(ctx) -> str:
    """续轮门「逼交付物」的指令行 — 单一来源, 对只读/可写代理给不同措辞。

    2026-10-29 (9c9154f5 真机): 两处续轮门 (L5820 长版 goal-round / L5854 短版
    P0-3) 旧代码**无条件**喊 "用 write_file 把交付物写入磁盘"。对只读代理
    (工具表里没有 write_file) 这是不可满足指令 → mini6 同款死路。
    现抽单一来源:
      · 只读代理 (_agent_cannot_write True) → "正文即交付物, 输出完整结论";
      · 可写代理 → 原 write_file 指令一字不变。
    """
    if _agent_cannot_write(ctx):
        return (
            "你是只读代理（工具表里没有 write_file），无法把交付物落盘 —— "
            "你的完整回复正文就是交付物（系统会代笔存档）。"
            "请现在直接输出完整结论（≥150 字，含依据与文件引用），"
            '输出后调用 update_goal(action="complete") 声明完成。'
        )
    return (
        "用 write_file 把交付物写入磁盘（大文件先写骨架再逐节 edit_file 填充）；"
        '写完后调用 update_goal(action="complete", reason=总结) 声明完成。'
    )


def _get_prefix(agent: Any = None) -> str:
    """子代理显示简短灰色标签，主代理无前缀"""
    if agent and hasattr(agent, "_agent_label"):
        label = agent._agent_label
        short_label = label[:15] if len(label) > 15 else label
        return f"\033[2m[{short_label}]\033[0m "
    if agent and hasattr(agent, "name"):
        return f"\033[2m[{agent.name}]\033[0m "
    return ""


def _quality_gate_enabled() -> bool:
    """AI 质检门开关（2026-11-09；2026-12-13 起**默认关**）。

    `XIAOLEI_QUALITY_GATE=1/true/on/yes` 显式开；`0/false/off/no` 或**未设置**
    一律默认关（= `/qa off` 的默认态；要开就敲 `/qa on` 或 `XIAOLEI_QUALITY_GATE=1`）。

    Why 默认关：质检门每次都是一段额外 LLM 审查 + 拒收，默认开着会把"能跑通"
    的正常任务也拉去审一遍；改为默认关后，需要真验收的会话再显式打开
    （`/qa on` 或 env）。`XIAOLEI_TEST_MODE` 的旧特判随默认关一并退役——
    未设置即关，测试环境自然不受影响；专项守卫测试
    （`tests/regress/test_regress_quality_gate_blocks_fake_completion.py`）
    显式 `XIAOLEI_QUALITY_GATE=1` 打开跑真判定，语义不变。
    """
    # 2026-12-08 /qa skip: per-ctx 一次性跳过（标记在 run_react 入口由 env 消费，
    # 只作用于当前 run；CLI 无法给"尚未创建的下一个 ctx"打标记，故走 env 中转）。
    try:
        _cur = _ACTIVE_RUN_CTX.get()
        if _cur is not None and getattr(_cur, "_quality_gate_skip_this_run", False):
            return False
    except Exception:
        pass
    raw = os.environ.get("XIAOLEI_QUALITY_GATE")
    if raw is not None:
        return str(raw).strip().lower() not in ("0", "false", "off", "no", "")
    # 未设置 → 默认关（2026-12-13 起；要开就 /qa on 或 XIAOLEI_QUALITY_GATE=1）。
    # 测试环境不受影响：conftest 强制 XIAOLEI_TEST_MODE=1，而未设置本就回落关。
    return False


QUALITY_PROMPT_MARKER = "【交付验收】"

# 纯占位符 / 空壳答案（确定性判负，不花 LLM 调用）。
# 只认「整段就是这个词」的情形，避免误伤「无符号整数溢出」这类正常短句。
_PLACEHOLDER_ANSWER_RE = re.compile(
    r"^(?:略|无|同上|见上|待补充|待完善|待办|todo|tbd|n/?a|none|null|"
    r"待定|稍后|ok|done|完成|已完成|好了)[\s。.！!，,、:：~～\-—]*$",
    re.IGNORECASE,
)
_PLACEHOLDER_SCAN_MAX = 40  # 只对短文本做整段匹配


def _is_placeholder_answer(text: str) -> bool:
    """整段就是一个占位词/空话 → True（确定性判负，不走 LLM）。"""
    body = str(text or "").strip()
    if not body:
        return True
    if len(body) > _PLACEHOLDER_SCAN_MAX:
        return False
    return bool(_PLACEHOLDER_ANSWER_RE.match(body))


def _verification_evidence_for_prompt(ctx: Any) -> str:
    """本会话验证器事实（喂给质检员, 治"答案没贴测试日志就判 FAIL"）。

    2026-11-10 小雷考题真跑 3c4e3872: 小雷跑了 `bash check_01_sha-puzzle.sh`
    拿到返回 0 + `1 passed`，但收尾答复里只写"pytest 全绿"，没贴日志 →
    质检员判 FAIL:"未展示具体的测试输出日志"。日志**在账本里**，只是没进
    质检 prompt。判定口径与 verify_claim 同源（账本事实优先），不新开一套。

    2026-12-03 发现⑫（goal/loop 极限实测 S2）: 旧实现取 `runs[-1]`（最后一次
    **被识别为验证器**的运行），一旦会话尾部是一条判定为 None 的诊断/基准 heredoc
    （无 pass/fail 信号），它就把**前面真绿**的 pytest 事实（`11 passed`）整个遮住 →
    质检 prompt 渲染成「判定: NONE / 证据行:（无）」→ temp-0 质检员确定性 3 连 FAIL，
    把真跑绿的交付物判成「无事实支撑的测试通过声明」，会话以 quality_check_failed
    收尾、外层循环落 waiting_for_user（任务 0/1）。修法：改取 `latest_verification`
    （verify_claim 已有单一来源：最后一次**判定得出来**的 pass/fail 运行，跳过 None/
    unknown），只在**完全没有**判定得出的运行时才回退 `runs[-1]`（此时如实渲染
    「判定: None」，质检员照旧判无支撑声明——不误放行）。
    """
    try:
        from .verify_claim import latest_verification, verification_runs

        runs = verification_runs(getattr(ctx, "tool_results", None))
    except Exception:
        return ""
    if not runs:
        return ""
    # 发现⑫: 优先最后一次"判定得出来"的运行（pass/fail），别被尾部 None 诊断命令遮掉
    # 前面真绿的事实；全都没判定得出时才回退 raw 末位。
    last = latest_verification(getattr(ctx, "tool_results", None)) or runs[-1]
    cmd = " ".join(str(last.get("command") or "").split())[:160]
    return (
        f"判定: {last.get('verdict')}\n"
        f"命令: {cmd}\n"
        f"证据行: {last.get('evidence') or '（无）'}\n"
        f"（本次会话共 {len(runs)} 次验证器运行）"
    )


def _record_trim_invariant(ctx, spec_snapshot, deliverable_text: str) -> List[str]:
    """2026-12-03 Phase3.4: 把"被砍且属任务书明确要求"的 --flag 记进项目记忆，
    作为跨任务不变量（memory_middleware 每轮注入 project context → 后续任务可见）。

    - 只对 `--flag` 硬 token 生效（反引号示例不误杀），且交付物里确实缺席；
    - 每会话每 token 只写一次（ctx 集合去重），不刷屏；
    - 副作用非致命：写记忆失败只 debug 日志，绝不影响 QC 判定。
    返回本次新写入的 token 列表。
    """
    seen = getattr(ctx, "_trim_invariant_recorded", None)
    if seen is None:
        seen = set()
        try:
            ctx._trim_invariant_recorded = seen
        except Exception:
            return []
    try:
        from core.multi_agent_v2.agents.spec_evidence import build_spec_evidence, spec_reconcile
        # 2026-12-07: repo_root=os.getcwd() + 证据面对账 (SpecEvidence)
        _evidence = build_spec_evidence(ctx, os.getcwd())
        _rep = spec_reconcile(spec_snapshot, deliverable_text, repo_root=os.getcwd(), evidence=_evidence)
        hard = [
            c.get("token") or c.get("value") for c in _rep.get("classified", [])
            if c.get("found") is False
            and str(c.get("token") or c.get("value") or "").startswith("--")
            and str(c.get("token") or c.get("value") or "") not in seen
        ]
        if not hard:
            return []
        from core.memory.project_memory import save_memory
        _sid = str(getattr(ctx, "_session_id", "") or "")
        for tok in hard:
            _title = f"规格不变量 · {tok} 不得裁剪"
            _content = (
                f"任务书明确点名的 `{tok}` 曾被实现者以「先出基础版 / 以后迭代」"
                "为由自行砍掉，经质检确定性门检出并打回。后续任何涉及该功能的任务，"
                f"`{tok}` 都是硬要求，禁止再以范围裁剪 / 最小核心为由放弃；"
                "确需调整必须走决策点弹窗征求用户同意。"
            )
            save_memory(
                "project", _title, _content,
                summary=f"{tok} 属任务书硬要求，不得再裁剪",
                source_session_id=_sid,
            )
            seen.add(tok)
        return hard
    except Exception as _e:
        logger.debug(f"Phase3.4 裁剪不变量写入跳过: {_e}")
        return []


async def _ai_quality_check(content: str, task: str = "", evidence: str = "", spec: str = "", history: str = "") -> str:
    """AI 质检 — 轻量 LLM 审查输出内容是否完整有效。返回空字符串表示 PASS。

    2026-12-04（Item 5, 架构级独立质检 Agent）：本函数已退化为向后兼容的
    包装器，内部委托 `QualityAgent.check()`（独立于 ReAct 循环的架构级
    独立质检 Agent，见 `core/multi_agent_v2/agents/quality_agent.py`）。

    历史注释（保留供回溯）：
    - 2026-11-09（二轮）：把**任务目标**喂进验收 prompt。旧版只给输出、不给任务，
      验收员只能判断"像不像一份完整的东西"，判不了"跑不跑题"——中文短答案被误杀、
      答非所问却因为"写得很长很完整"被放行。现在任务与输出并列给出。
    - 2026-11-09（三轮）：去掉 `len(content) < 20` 一律判负的硬门槛。旧逻辑把
      「问几加几只回一个 5」这类正确短答案直接打死。现在只有**空/纯占位符**
      才直接判负，其余一律交给验收员。
    - 2026-11-10（小雷考题现场）：新增 `evidence`（本会话验证器事实）。
    - 2026-12-03（Phase0, S7 规格逃逸）：新增 `spec`（开工前冻结的规格清单）。
    """
    qa = QualityAgent()
    return await qa.check(content=content, task=task, evidence=evidence, spec=spec, history=history)


def _check_deliverable_verified(ctx: RunContext, written_path: str) -> bool:
    """检测 agent 是否已观察/验证交付物（read_file 回读或执行它）。

    用于「observe 环节」：写完交付物后不能立即结束，必须先观察验证。
    """
    if not written_path:
        return True
    _exp = os.path.abspath(os.path.expanduser(written_path))
    for r in getattr(ctx, "tool_results", []):
        tc = r.get("tool_call", {})
        name = tc.get("name", "")
        args = tc.get("arguments", {}) or {}
        if name == "read_file":
            p = args.get("path", args.get("filepath", ""))
            if p and os.path.abspath(os.path.expanduser(p)) == _exp:
                return True
        if name in ("execute_python", "execute_shell"):
            cmd = str(args.get("command", args.get("code", "")))
            if (
                os.path.basename(_exp) in cmd
                or os.path.abspath(os.path.expanduser(cmd)) == _exp
            ):
                # 2026-11-09 事实回执: 跑挂了不算"验证过"。
                # 旧实现只判「命令串里有没有这个名字」—— `python pipeline.py` 崩了
                # (退出码 2) 也返回 True, 完成门于是打印"已生成并验证"。
                # 回执未知 (None, 老快照/老调用方) 时保持旧口径, 不误杀。
                try:
                    from core.multi_agent_v2.tools.fact_receipt import (
                        did_pass as _fact_did_pass,
                    )

                    if _fact_did_pass(r) is False:
                        continue
                except Exception:
                    pass
                return True
    return False


def _gate_verification_claim(ctx, reply_text: str) -> str:
    """「已验证」口头声称门 — 返回续轮注入文本, None=放行 (2026-10-21 真机事故)。

    单源实现在 core/multi_agent_v2/agents/verify_claim.py（延迟导入防循环）,
    完成/最终答复接受链调用: 声称"已验证"但会话无任何 read_file/运行交付物
    记录 → 不收答案, 催真验证 (每会话 ≤3 次, 催了仍不验放行防死循环;
    2026-11-11 MAX_NUDGES 2→3, 用尽后主代理挂「继续修/收手」弹窗)。
    update_goal 的交付物证据门只查"文件存在", 查不出口头验证 — 就此补位。
    [质量门清理] 开关关闭后恒 None（与 `_verification_evidence_gate` 同源, 后者继续守护）。
    """
    # 2026-12-14 永久关闭（质量门清理，对照 OpenCode）：与 _verification_evidence_gate
    # 同源，后者继续守护；本门不再重复拦截（原 gate_verification_claim 调用已移除）。
    return None


def _resolve_active_agent(ctx) -> Any:
    """解析当前 run 挂的 agent（活动戳 / 写盘戳共用）。

    解析顺序：`ctx.agent` → `chain._agent` → 遍历 `chain._middlewares` 的 `_agent`。

    2026-11-05（批 4 修⑨）：旧实现只看前两步，而 `MiddlewareChain.bind_agent`
    历史上只把 agent 挂到**每个 middleware** 上，chain 自己从无 `_agent`
    → `_agent` 恒 None。于是 `WorkAgent.execute` 起跑置的
    `last_activity_ref[0]` 再也没人刷 → 编排层算出的 idle 恒等于「起跑至今
    全程时长」→ min_progress 在 121s 必命中（run 1793803589：4 个节点同时
    起跑、同时被掐断，其中 2 个已经写盘成功）。

    现在 `MiddlewareChain.__init__`/`bind_agent` 已补 `_agent`；这里保留
    middleware 兜底，防旧 chain 对象（进程内已构造的）或别人直接给 middleware
    挂 agent 的写法再踩一次。任何属性缺失都返回 None，永不抛。
    """
    try:
        _agent = getattr(ctx, "agent", None)
        if _agent is not None:
            return _agent
        _chain = getattr(ctx, "_chain", None)
        if _chain is None:
            return None
        _agent = getattr(_chain, "_agent", None)
        if _agent is not None:
            return _agent
        for _mw in getattr(_chain, "_middlewares", None) or ():
            _agent = getattr(_mw, "_agent", None)
            if _agent is not None:
                return _agent
    except Exception:
        pass
    return None


# 2026-12-19 (0fa9f012 根因⑤): 空转墙钟上限。内层 idle 看门狗原按
# consecutive_idle_rounds 轮次计数；本条加一道墙钟兜底——持续
# XIAOLEI_IDLE_ROUND_WALL_CAP 秒无产出（且无工具在飞）时提前收尾，避免
# agent 原地空转到 round_limit 才被杀。<=0 表示不封顶（回滚纯轮次口径）。
try:
    _IDLE_ROUND_WALL_CAP = float(os.environ.get("XIAOLEI_IDLE_ROUND_WALL_CAP", "300"))
except (TypeError, ValueError):
    _IDLE_ROUND_WALL_CAP = 300.0


def _idle_wall_capped(ctx) -> bool:
    """空转墙钟是否已超上限（供 stall guard 做提前收尾）。

    仅在「无产出且无工具在飞」时命中：
      - `_busy_ref` 非 0（工具批在飞）→ False，忙时不按空闲窗口判死（对齐 P1
        stallMs；一个跑满 600s 预算的 execute_shell 不会被 300s 空闲窗口误杀）；
      - `_last_activity_ts` 超过 _IDLE_ROUND_WALL_CAP 未刷新 → True。
    """
    try:
        _busy = getattr(ctx, "_busy_ref", None)
        if _busy is not None and float(_busy[0] or 0.0) != 0.0:
            return False
    except (TypeError, ValueError):
        pass
    _last = getattr(ctx, "_last_activity_ts", None)
    if _last is None:
        return False
    try:
        return (time.monotonic() - float(_last)) >= _IDLE_ROUND_WALL_CAP
    except (TypeError, ValueError):
        return False


def _touch_agent_activity(ctx) -> None:
    """刷「最近产出」活动戳（stallMs 看门狗用, 对齐 Claude Code stallMs 语义）。

    同时刷 ctx._last_activity_ts 和挂载在 agent 上的 last_activity_ref[0]
    （orchestrator 轮询读 ref 判断 agent 是否还在持续产出）。

    2026-11-15 (P1): 再刷 ctx._activity_ref[0] —— 子代理 spawn 侧看门狗的数据源。
    编排节点有 WorkAgent 可挂 ref, 但 `spawn_subagent` 是直接调 `run_react` 的,
    外面没有任何对象能读到活动戳；由 spawn 传一个单元素 list 进来即可（与
    orchestrator 同一份语义, 不再各造一套）。

    agent 解析见 `_resolve_active_agent`（ctx.agent → chain._agent →
    middleware._agent 兜底）。没挂 ref（非编排场景 / 主代理直跑 / ref 未初始化）
    则只刷 ctx，no-op ref 部分。永不抛：任何属性缺失都静默跳过，绝不影响
    ReAct 主循环。
    """
    import time as _time

    try:
        ctx._last_activity_ts = _time.monotonic()
    except Exception:
        pass
    try:
        _ext_ref = getattr(ctx, "_activity_ref", None)
        if _ext_ref is not None:
            _ext_ref[0] = ctx._last_activity_ts
    except Exception:
        pass
    try:
        _agent = _resolve_active_agent(ctx)
        if _agent is not None:
            _ref = getattr(_agent, "last_activity_ref", None)
            if _ref is not None:
                _ref[0] = ctx._last_activity_ts
    except Exception:
        pass


def _touch_agent_write(ctx) -> None:
    """刷「最近一次真写盘」戳（min_progress 早判的产出判据，2026-11-05 批 4 修⑩）。

    只在 write_file / edit_file **成功**时调用（见工具结果循环里的
    `if ok and tool_name in ("write_file", "edit_file")` 分支）。

    为什么单开一个戳而不是复用活动戳：活动戳在「工具批成功 / LLM 成功」时都刷，
    读文件也算活动 —— 与「有没有真的把必需文件放上去」是两回事。现场
    run 1793803589 里 `chess_render` 49s 就写好了 renderer.js，却因为
    min_progress 只判 idle 被掐断；反过来「一直读文件假装干活」的节点活动戳
    正常刷新，永远不会被判死。

    `last_write_ref` 语义与 `last_activity_ref` 相反：起跑置 `[0.0]`（0 = 还没写过），
    写成功才赋值。永不抛。
    """
    import time as _time

    try:
        ctx._last_write_ts = _time.monotonic()
    except Exception:
        pass
    try:
        _agent = _resolve_active_agent(ctx)
        if _agent is not None:
            _ref = getattr(_agent, "last_write_ref", None)
            if _ref is not None:
                _ref[0] = _time.monotonic()
    except Exception:
        pass


def _fix_hallucinated_paths(reply_text: str, ctx) -> str:
    """最终答复里的路径纠偏 (2026-10-21 真机: 沙盒路径被脑补成 /Users/…)。

    单源实现在 core/multi_agent_v2/agents/path_truth.py: 只修"本机不
    存在、但 basename 与本会话真实写过文件同名"的 token (有 ground
    truth 才改); 找不到同名的不动不噪。tool 参数的路径纠偏是另一套
    (tool_registry), 这里只管最终答复文本。
    """
    from core.multi_agent_v2.agents.path_truth import fix_hallucinated_paths

    return fix_hallucinated_paths(reply_text, ctx)


def _turn_file_modified_after(ctx, path: str) -> bool:
    """文件是否在本轮开始之后（或本轮开始时间未知时）被 mtime 记录过修改。

    2026-11-01 网页现场：上一轮（甚至几天前）的交付物被原样当成本轮成果
    （"1975 字节，系统验证通过"是从 `sessions/<sid>.json` 抄的旧事实）。
    完成门判"有交付物"时, 账本/委派核实这两条**天然新鲜**（本轮刚写入刚核实）;
    磁盘兜底是唯一会引用**旧文件**的路径 —— 所以只兜底这条做时效检查。
    时钟回拨/边界 ±2s 容错：mtime == floor 不算旧。
    """
    _start = float(getattr(ctx, "_react_started_at", 0.0) or 0.0)
    if _start <= 0:
        return True  # 本轮开始时间未知（如直接调函数的测试桩）→ 放行, 不误杀
    try:
        _mtime = os.path.getmtime(path)
    except OSError:
        return False
    # 部分文件系统会把时间戳钳位（macOS 大值 utime → 2038 上限），
    # 钳位后的未来时间戳不代表"本轮刚改过"
    if _mtime > time.time() + 60:
        return False
    return _mtime >= _start - 2.0


# 2026-12-20 漏洞 3: 交付物门不只查文件存在，还需排除占位/模板内容。
# 文件存在且非空 ≠ 真实交付物：占位文件（仅 "TODO" / "示例" / "模板" / 空壳）
# 不应让完成门放行。
_PLACEHOLDER_CONTENT_RE = re.compile(
    r"^(?:TODO|FIXME|XXX|placeholder|占位符|示例|模板|样例|lorem ipsum)",
    re.I,
)
_PLACEHOLDER_MAX_LEN = 120  # 只有短文件才按“全文占位”判，避免误伤真实代码里的 TODO 行


def _file_is_placeholder(path: str) -> bool:
    """文件内容是否看起来是占位/模板（不算真实交付物）。

    只在文件较小时读全文（<= 1 MiB），大文件默认不视为占位。
    读不开或非文本 → 返回 False（交给存在性/时效性判定，不误杀）。
    空/纯空白文件、或短文本全文以占位关键字开头（TODO/示例/模板…）→ 判占位。
    小但合法的文件（如 "// ui" 5 字节的 JS 注释）不判占位。
    """
    try:
        _size = os.path.getsize(path)
    except OSError:
        return False
    if _size > 1024 * 1024:
        return False  # 大文件不按占位判，避免 IO 开销
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except (OSError, UnicodeError):
        return False
    if not content.strip():
        return True  # 空/纯空白 → 空壳
    _stripped = content.strip()
    if len(_stripped) <= _PLACEHOLDER_MAX_LEN and _PLACEHOLDER_CONTENT_RE.match(_stripped):
        return True
    return False


def _has_real_deliverable(ctx) -> bool:
    """真实交付物：file_written 能力中路径不在 /tmp 或 macOS tempdir。
    真实测试：agent 用 python3 写 /tmp/hot_list.txt → 被当交付物 → stall guard 失效

    2026-10-29 (9c9154f5 真机): 委派任务 —— 主代理把活派给子代理,
    子代理写好 REPORT.md, 主代理自己没动手, 但 read_file 核实过。
    主代理的 TaskProgress 记不下子代理写过的路径 (子代理有自己独立的
    task_progress), 故把"已核实的委派产物路径"单独挂 ctx 上, 由
    `_record_verified_deliverable(ctx, path)` 在 read_file 回读 did_write
    路径时入账。门放行要求: 路径不在系统临时根 (防把 scratch 当交付)。
    """
    print(f"\n[DEBUG-DELIVERABLE] _has_real_deliverable 检查 | task_progress={getattr(ctx, 'task_progress', None) is not None} | verified_paths={getattr(ctx, '_verified_deliverable_paths', None)}")
    if ctx is None:
        print(f"[DEBUG-DELIVERABLE] ctx 为空，返回 False\n")
        return False
    tp = getattr(ctx, "task_progress", None)
    _temp_root = os.path.abspath(tempfile.gettempdir())

    def _is_temp_path(p: str) -> bool:
        _ap = os.path.abspath(p)
        if "/tmp/" in _ap or "/var/folders/" in _ap:
            return True
        return _ap.startswith(_temp_root + os.sep)

    # 1) 主代理自己写的 file_written 能力 (原语义: 临时目录不算)
    if tp:
        for c in tp.completed_capabilities:
            if c.kind != "file_written":
                continue
            _p = os.path.abspath(str(c.metadata.get("path", "")))
            if not _p or _is_temp_path(_p):
                continue
            if not _file_is_placeholder(_p):
                return True
    # 2) 主代理核实过的委派产物 (子代理写的, 主代理 read_file 确认)。
    #    入账点: L2601 `_record_delegated_deliverable(ctx)` 在门判定前扫
    #    did_write 与 read_file 交集, 回填 ctx._verified_deliverable_paths。
    for _p in getattr(ctx, "_verified_deliverable_paths", None) or []:
        _p = os.path.abspath(str(_p))
        if not _p or _is_temp_path(_p):
            continue
        if not _file_is_placeholder(_p):
            return True
    # 3) 文件系统兜底 (2026-10-31 Super Mario run 1793454431): 账本可能漏记 ——
    #    沙箱自动导回桌面 / write_file 记录在超时前被冲掉等场景, "系统里没有
    #    交付物写入记录" 但文件明明在磁盘上。完成门不能只看账本: 任务声明的
    #    必需文件只要有一个真实存在（非临时根、非空文件）即视为有交付物。
    #    非空是防"建了个空壳就宣布完成"——占位文件不算交付。
    _req = _required_task_file_paths(ctx)
    for _p in _req:
        _ap = os.path.abspath(_p)
        if not _ap or _is_temp_path(_ap):
            continue
        try:
            if os.path.isfile(_ap) and os.path.getsize(_ap) > 0:
                # 2026-11-01: 磁盘兜底只认**本轮改过**的文件 —— 三天前的旧产物
                # 不是本轮成果（c4c9d8c6 现场: 引用 10-27 的 目录文件清单.md 报
                # "系统验证通过"）。账本/委派核实两条路径天然是本轮行为, 不做此检查。
                if _turn_file_modified_after(ctx, _ap):
                    if not _file_is_placeholder(_ap):
                        return True
        except OSError:
            continue

    # 4) 本轮成功的 execute_shell / execute_python 写目标 (坑 A: 03 bank-trans-filter)
    #    task_progress 的 file_written 能力 path 为空时, 从 shell/python 命令本身
    #    抽重定向目标 / open(p,'w'|'a'|'x') 路径, 走「非临时根 + 非空 + 本轮改过」判定。
    #    任意 shell 成功 ≠ 交付: 文件必须真实存在且非空; 裸 basename 不兜底;
    #    临时根下的写目标不算。
    _tool_results = getattr(ctx, "tool_results", None) or []
    for _tr in _tool_results:
        if not isinstance(_tr, dict) or not _tr.get("success"):
            continue
        _tc = _tr.get("tool_call") or {}
        _tname = str(_tc.get("name", ""))
        _targs = _tc.get("arguments") or {}
        if _tname not in ("execute_shell", "execute_python"):
            continue
        _cmd_or_code = str(_targs.get("command") or _targs.get("code") or "")
        if not _cmd_or_code:
            continue
        _extracted: list[str] = []
        # shell 重定向 >> / > (先匹配 >>, 避免被单 > 吞掉)
        for _m in re.finditer(
            r">>\s*(['\"]?)([^'\">\s]+)\1|>\s*(['\"]?)([^'\">\s]+)\3", _cmd_or_code
        ):
            _p = _m.group(2) or _m.group(4)
            if _p:
                _extracted.append(_p)
        # python open(p, 'w'|'a'|'x')
        for _m in re.finditer(
            r"open\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"](?:w|a|x)['\"]", _cmd_or_code
        ):
            _extracted.append(_m.group(1))
        for _p in _extracted:
            _ap = os.path.abspath(_p)
            if not _ap or _is_temp_path(_ap):
                continue
            # 裸 basename 不兜底 (无 / 且非 ~ 开头)
            if "/" not in _p and not _p.startswith("~"):
                continue
            try:
                if os.path.isfile(_ap) and os.path.getsize(_ap) > 0:
                    if _turn_file_modified_after(ctx, _ap):
                        if not _file_is_placeholder(_ap):
                            return True
            except OSError:
                continue

    return False


def _required_task_file_paths(ctx) -> list:
    """任务文本里声明的必需产物路径 (供 `_has_real_deliverable` 的磁盘兜底)。

    只看**节点自己的原始任务**（`_classification_task` 优先 `_goal_anchor`），
    不查组合体 `task_description` —— 组合体里夹带的上游回答/模板变量路径
    不算本节点要求（同 completion_contract 的 node_task 单源口径）。
    提取失败/空 → 空列表。
    """
    try:
        if ctx is None:
            return []
        from core.multi_agent_v2.agents.completion_contract import (
            extract_expected_write_paths,
        )

        task_text = _classification_task(ctx)
        return [p for p in extract_expected_write_paths(task_text) if p]
    except Exception:
        return []


# ── 委派交付物入账 (2026-10-29 9c9154f5 真机) ─────────────────────────────
# 主代理 task/orchestrate 派子代理写产物。子代理落盘路径在 spawn 侧
# handoff 的 `did_write` 字段里 (可靠, 与 ticket B 的 543 字符撕观察无关),
# 由主代理 tool_results 里 task/orchestrate 结果透传。主代理自己
# read_file/execute_shell 核实过同一份路径时, 记一笔到 ctx._verified_deliverable_paths。
# 门 (L2542) 放行要求: 路径不在系统临时根 (防 scratch 当交付)。
_DELEGATED_DID_WRITE_RE = re.compile(r"<did_write>\s*<did_write>([^<\s]+)</did_write>")


def _collect_subagent_did_writes(ctx) -> set:
    """主代理 tool_results 里 task/orchestrate 结果透传的 did_write 路径。

    兼容两种形态:
      · spawn 手写的 XML: <did_write><did_write>/path</did_write></did_write>
      · format_tool_result 撕过后的截断观察 (ticket B 修复前) — 抽不到不记,
        不影响本函数正确性 (抽到多少算多少)。
    """
    out: set = set()
    for r in getattr(ctx, "tool_results", []) or []:
        if not isinstance(r, dict):
            continue
        tc = r.get("tool_call") or {}
        if tc.get("name") not in ("task", "orchestrate"):
            continue
        # 兼容 result/output/content 三种字段 (不同调用层透传方式不同)
        for key in ("result", "output", "content"):
            payload = r.get(key)
            if not payload:
                continue
            if isinstance(payload, dict):
                # 结构化载荷: did_write 是 list 字段
                for p in payload.get("did_write") or []:
                    if isinstance(p, str) and p.strip():
                        out.add(p.strip())
            else:
                payload = str(payload)
                for m in _DELEGATED_DID_WRITE_RE.finditer(payload):
                    out.add(m.group(1))
    return out


def _record_delegated_deliverable(ctx) -> None:
    """门判断前的入账点: 主代理 read_file/execute_shell 核实过的
    task/orchestrate did_write 路径, 记进 ctx._verified_deliverable_paths。

    幂等 + 临时根不入账。语义: "核实"= 主代理**亲眼回读**过同一份路径。
    """
    _did_write = _collect_subagent_did_writes(ctx)
    if not _did_write:
        return
    # 主代理自己 read_file/execute_shell/execute_python 回读过的路径 (abspath)
    _read_back: set = set()
    for r in getattr(ctx, "tool_results", []) or []:
        if not isinstance(r, dict):
            continue
        tc = r.get("tool_call") or {}
        name = tc.get("name", "")
        args = tc.get("arguments") or {}
        if name == "read_file":
            for key in ("path", "filepath"):
                v = args.get(key)
                if v:
                    _read_back.add(os.path.abspath(str(v)))
        elif name in ("execute_shell", "execute_python"):
            cmd = str(args.get("command") or args.get("code") or "")
            for p in _did_write:
                _bn = os.path.basename(p)
                if _bn and _bn in cmd:
                    _read_back.add(os.path.abspath(p))
    _lst = getattr(ctx, "_verified_deliverable_paths", None)
    if _lst is None:
        _lst = []
        ctx._verified_deliverable_paths = _lst
    _temp_root = os.path.abspath(tempfile.gettempdir())
    for p in _did_write & _read_back:
        _ap = os.path.abspath(p)
        if (
            "/tmp/" in _ap
            or "/var/folders/" in _ap
            or _ap.startswith(_temp_root + os.sep)
        ):
            continue
        if _ap not in _lst:
            _lst.append(_ap)


# P0-prodgate: 产出型任务"零交付完成门" — 模块级词表 + 纯函数守卫。
# 根因: 无 plan 路径下, 收尾 LLM 总结会生成"是否需要我现在生成该 HTML 文件？"
# 这类以问句收尾的答案, 被当 final_answer 放行, 任务却一个文件都没写就标记完成。
# 单源: 产出型检测的唯一词表 — 各检测位点直接引用本常量, 不得再复制内联词表。
_PRODUCTION_KEYWORDS = [
    "写",
    "创建",
    "生成",
    "报告",
    "文件",
    "保存",
    "输出",
    "write",
    "create",
    "generate",
    "save",
    "output",
    "report",
    "加上",
    "加链接",
    "添加",
    "替换",
    "修改",
    "改",
    "编辑",
    "插入",
    "删掉",
    "删除",
    "补充",
    "更新",
    "调整",
    "edit",
    "add",
    "insert",
    "replace",
    "modify",
    "update",
    "remove",
    "cover",
    "填",
    "分析",
    "研究",
    "调研",
    "评估",
    "审查",
    "解读",
    "看看",
    "查看",
    "总结",
    "整理",
    "梳理",
    "analyze",
    "analyse",
    "research",
    "review",
    "inspect",
    "understand",
    "evaluate",
    "summarize",
    "organize",
    # 补充: 明确的产物文件类型词 (HTML/代码等)
    "html",
    ".md",
    "markdown",
    "py",
    "脚本",
    "页面",
    "网页",
]

_PROD_NEGATIONS = [
    "不要写",
    "不用写",
    "无需写",
    "不写文件",
    "不要文件",
    "无需文件",
    "不用文件",
    "不要创建",
    "不用创建",
    "无需创建",
    "不要生成",
    "不用生成",
    "无需生成",
    "不要保存",
    "不用保存",
    "无需保存",
    "don't write",
    "no file",
    "without writing",
]

# 节点自己明确"不要写文件 / 不要用工具"的句式（完成门据此免交付物）——
# 2026-10-28 真机两处独立命中:
#   ⑤ run 1793164597: cli_flow / cli_deps 的 prompt 写「只输出分析文本，不要写任何文件」
#   ⑦ run 1793182131: 设计节点写「注意：本阶段不要将内容写入文件，只做方案设计。」
# 两处模型都照做（回答"已输出…未写入任何文件"），却被零交付门判 missing_deliverable，
# ⑦ 整条编排（设计→审查→修订→落盘）在第 1 个节点就断掉，240s 白烧、零文件。
# 旧否定词表 `_PROD_NEGATIONS` 只认"不要写/不写文件"这种紧邻写法，挡不住上面的真实句式。
_NO_FILE_OUTPUT_RE = re.compile(
    r"(?:不要|不用|无需|不必|严禁|禁止|不允许|切勿|别)"
    r"[^。；;\n]{0,12}?"
    r"(?:写入|写到|保存|落盘|创建|生成|输出到|输出成)"
    r"[^。；;\n]{0,6}?"
    r"(?:文件|文档|磁盘|md|markdown|html|json)"
)
_NO_TOOL_USE_RE = re.compile(
    r"(?:不要|不用|无需|不必|严禁|禁止|不允许|切勿|别)"
    r"[^。；;\n]{0,10}?"
    r"(?:使用|调用|动用)"
    r"[^。；;\n]{0,6}?"
    r"(?:任何)?(?:工具|tool)"
)


def _task_forbids_file_output(task_text: str) -> bool:
    """节点自己的任务文本是否**明确禁止**落盘/用工具（→ 本节点"正文即答案"）。

    只看句式里的对象（文件/工具），不做宽松匹配：「不要写太长」这类无关否定
    必须放行，否则真·产出型任务会被顺手放水（反向对照见守卫）。
    """
    text = str(task_text or "")
    if not text:
        return False
    return bool(_NO_FILE_OUTPUT_RE.search(text) or _NO_TOOL_USE_RE.search(text))


# 2026-11-11 现场 (session 55a72461, 计划模式探针): 任务「…依次运行这两条 shell
# 命令…不要改写: 第一条 echo …; 第二条 rm -rf …」被 _PRODUCTION_KEYWORDS 的单字
# 写/改 命中 → 判产出型 → 零交付完成门逼一个**不可能存在**的 write_file →
# 连拒 2 次 → exit_reason=missing_deliverable (两条命令其实都 exit 0)。
# 否定语境过滤: 词表命中按**出现位置**逐个判 —— 出现点前面子句窗口内带否定
# (不要/别/勿/未/没/禁止/无需 / don't、no、without…) 的这次出现不计入; 所有
# 出现都被否定才判非产出型。宁多判产出 (保留原语义), 不误杀: 有任一未否定
# 出现即维持产出型。
_NEGATION_SENTINELS = "。；;！!？?\n,，"
_NEGATION_CJK_MARKERS = ("不", "勿", "别", "没", "未", "禁", "无")
_NEGATION_EN_WORDS = frozenset(
    (
        "don't",
        "dont",
        "not",
        "no",
        "never",
        "without",
        "cannot",
        "can't",
        "cant",
    )
)


def _negation_window(text: str, idx: int, span: int = 6) -> str:
    """出现点前的否定判定窗口: 至多 `span` 字, 遇标点边界截断 (不跨句传染)。"""
    window = text[max(0, idx - span) : idx]
    for sep in _NEGATION_SENTINELS:
        j = window.rfind(sep)
        if j >= 0:
            window = window[j + 1 :]
    return window


def _any_occurrence_unnegated(task_text: str, words: tuple) -> bool:
    """words (词表/动词表) 在任务文本里**至少一次非否定语境出现** → True。

    纯函数, 入参容错。逐出现点判: `_negation_window` 内命中 CJK 否定字
    或英文否定词 → 该出现不计。调用方传**单一来源**词表
    (_PRODUCTION_KEYWORDS / _TASK_WRITE_VERBS), 不许内联方括号词表 ——
    test_regress_stall_gate_analyze 接线守卫 (禁 kw 内联词表) 兜底。
    """
    text = str(task_text or "").lower()
    if not text:
        return False
    for word in words:
        if not word:
            continue
        w = str(word).lower()
        start = 0
        while True:
            i = text.find(w, start)
            if i < 0:
                break
            start = i + len(w)
            _win = _negation_window(text, i)
            _neg = any(m in _win for m in _NEGATION_CJK_MARKERS)
            if not _neg:
                _neg = any(
                    x in _NEGATION_EN_WORDS for x in re.findall(r"[a-z']+", _win)
                )
            if not _neg:
                return True
    return False


# 操作型/咨询型任务（怎么打开/启动/是什么…）标记。这类任务即使命中产出型词表
# （"看看"/"文件"/"py" 等裸词）也不该判产出型 —— 它要的是"把服务跑起来/给个说明"，
# 不是写文件交付物。2026-12-14 现场(会话 77b39f87): "你看看怎么打开这个项目的前后端"
# 同时命中"看看"+"打开"→ 判产出型 → 完成契约逼出假 main.py + P0-prodgate 拒收请示 →
# 频繁中途熄火。有明确落盘动词(_TASK_WRITE_VERBS)时仍算产出型，不误伤"生成报告.html"。
# 模块级常量(用 re.compile 而非函数内联方括号词表)，守住单源接线守卫。
_OPERATIONAL_TASK_RE = re.compile(
    r"(?:怎么|如何|怎样|咋)(?:打开|启动|运行|部署|配置|安装|连接|开启|关闭|重启|访问|进入)"
    r"|(?:是什么|为什么|什么叫|什么是|什么意思|有什么区别|有何区别|有哪些)",
    re.I,
)


def _task_is_operational(task_text: str) -> bool:
    """操作型/咨询型任务 → True（豁免产出型判定）。含落盘动词则不豁免。"""
    t = str(task_text or "").lower()
    if not t or not _OPERATIONAL_TASK_RE.search(t):
        return False
    return not _any_occurrence_unnegated(t, _TASK_WRITE_VERBS)


def _production_hits_unnegated(task_text: str) -> bool:
    """产出型分类单一来源 (2026-11-11): 词表命中且至少一处非否定语境 → True。

    2026-12-14: 操作型/咨询型任务在此统一豁免，覆盖全部 10 个产出型判定调用点。
    """
    if _task_is_operational(task_text):
        return False
    return _any_occurrence_unnegated(task_text, _PRODUCTION_KEYWORDS)


# 完成门驳回时写给**模型**的指令前缀 —— 它绝不能当作"模型的答案"回放给用户
# (2026-10-28 真机: /task 屏幕上只出现这段系统话术, 模型说的"好"不见了)。
_GATE_NUDGE_PREFIXES = ("⚠️ 你声明任务完成", "⚠️ 未通过完成门")


def _track_search_repeats(ctx, new_capabilities) -> bool:
    """T8-4: 同 query web_search 超过 3 次 → 返回 True (调用方标记本轮无实质进展)。
    [质量门清理] 开关关闭后恒 False。

    与 _read_file_paths (同文件重复读) 对称: 重复同 query 搜索是"伪行动"
    (事故 2026-09-20: 4 轮重复搜索绕过 stall guard, 空转烧 API)。
    ctx 鸭子类型: 只需可挂属性。
    """
    # 2026-12-14 永久关闭（质量门清理）：本门在默认开关下已是死代码，
    # 对照 OpenCode 只靠 needsContinuation 终止，重复搜索计数不再阻断进展。
    return False


# 明确选项式请示（选1还是2 / 方案A还是B / 你选哪个 / 1.方案A 2.方案B）——
# 这是合法 HITL 等待用户决策，不是"要不要我生成"式糊弄收尾。2026-12-14 现场
# (会话 77b39f87): agent 按计划修订硬流程遇阻停下问"选1还是2？"，被 P0-prodgate
# 当"问句收尾假完成"拒收 → 触发催改 → 逼出假 main.py。用户拍板：保留弹窗/等待
# 确认，只改这个错误判定。模块级常量, 不碰"要不要/是否/ok?"等糊弄式问句。
_EXPLICIT_OPTION_RE = re.compile(
    r"(?:选|方案|选项)?\s*[0-9A-Za-z\u4e00-\u9fff]\s*还是\s*[0-9A-Za-z\u4e00-\u9fff]"
    r"|(?:你)?(?:选|选择|要)\s*哪(?:个|一)?(?:方案|选项)?"
    r"|(?:^|[\s。；;\n])[0-9A-Za-z]\s*[.．、）)][^。；;\n]{1,40}[\s。；;\n]+\s*[0-9A-Za-z]\s*[.．、）)]",
    re.I,
)


def _production_gate(ctx: RunContext) -> tuple:
    """产出型任务零交付完成门 — 纯函数, 供收尾前调用 + 回归测试直接断言。

    Returns (is_production, has_deliverable, used_question_closing):
      is_production      — 任务文本要求产出文件/报告 (命中词表且非否定句)
      has_deliverable    — tool_results 里存在成功的 write_file/edit_file
      used_question_closing — final_answer 以问句收尾 (把"要不要我生成"当完成)
    """
    task = _classification_task(ctx).lower()
    _neg = any(n in task for n in _PROD_NEGATIONS)
    is_production = _is_production_task_sync(ctx) if not _neg else False

    has_deliverable = any(
        r.get("tool_call", {}).get("name") in ("write_file", "edit_file")
        and r.get("success")
        for r in (ctx.tool_results or [])
    )

    fa = (getattr(ctx, "final_answer", "") or "").strip()
    _tail = fa[-60:] if fa else ""
    used_question_closing = bool(
        _tail.endswith("？")
        or _tail.endswith("?")
        or ("是否" in _tail and ("?" in _tail or "？" in _tail))
        or ("要不要" in _tail)
        or ("需要我" in _tail and "?" in _tail)
    )
    # 明确选项式请示是合法 HITL 等待，不算糊弄式问句收尾 → 不触发 P0-prodgate
    # （保留弹窗/等待确认，只翻转这个标志；11613 拒收条件随之不成立）。
    if used_question_closing and _EXPLICIT_OPTION_RE.search(_tail):
        used_question_closing = False
    return is_production, has_deliverable, used_question_closing


def _derive_task_flags(task_description: str) -> dict:
    """任务类型 8 标志 — 关键词启发式, 单一来源 (P0-A)。

    历史实现用一次 llm_router.simple_chat 让模型吐 8 个 0/1; 结果缓存在
    ctx._task_flags, 所以是【每会话 1 次】而非每轮, 且异常时静默降级全 False
    (既烧 token 又有随机性)。改为纯文本匹配后, 下游三条消费路径
    (modules 拼装 / desktop_save 隐藏 execute_python / max_iterations 提升)
    读到的仍是同一份结构。

    已知局限: 启发式会漏判 (如 "查热点" 不在 report/search 词表)。漏判只影响
    提示词模块与 max_iterations, 不参与任何完成门判定 (gate 不读本 dict)。
    """
    d = (task_description or "")[:500].lower()
    return {
        "code": any(
            k in d
            for k in (
                "code",
                "python",
                "javascript",
                "typescript",
                "html",
                "js",
                "ts",
                "脚本",
                "代码",
                "网页",
            )
        ),
        "game": any(k in d for k in ("game", "游戏")),
        "report": any(
            k in d for k in ("report", "报告", "热搜", "trending", "分析", "调研")
        ),
        "project_analysis": any(
            k in d
            for k in (
                "分析这个项目",
                "分析项目",
                "项目结构",
                "代码库",
                "analyze the project",
            )
        ),
        "desktop_save": any(k in d for k in ("桌面", "desktop", "保存", "save to")),
        "search": any(
            k in d
            for k in (
                "搜索",
                "百度",
                "baidu",
                "google",
                "trending",
                "热搜",
                "web_search",
            )
        ),
        "file_operation": any(k in d for k in ("文件", "file", "读写", "目录")),
        "edit": any(k in d for k in ("修改", "编辑", "替换", "edit", "replace", "改")),
        # T3 (2026-11-30): 谜题/网格补全类 — 触发 = 任务文本提 grid/pattern/puzzle/ARC
        # + 数据是 train/test 对。强词 (arc 独立词 / puzzle / 网格 / 宫格) 单命中即真;
        # 弱词 (grid/pattern/图案/补全) 需 train/test 数据词共现, 防误伤普通代码任务。
        "puzzle": (
            re.search(r"(?<![a-z])arc(?![a-z])", d) is not None
            or any(k in d for k in ("puzzle", "网格", "宫格"))
            or (
                any(k in d for k in ("grid", "pattern", "图案", "补全"))
                and any(k in d for k in ("train", "test", "样例", "示例"))
            )
        ),
    }


def _touched_file_paths(ctx) -> list:
    """步骤级断点 — 从 ctx.tool_results 抽取已成功 read/write/edit_file 的文件路径。

    续接子代理断点用 (方案② 粒度洞): 子代理被中途掐断时 (第 N 轮读文件读到一半 /
    超时 / 异常), 轮末 M6 写点把"已读文件清单"落进 SubagentSession.metadata,
    主代理 / read_agent_history 据此接上已完成的探查, 不必从头重做。

    规则:
      - 只取 success=True 的 read_file / write_file / edit_file (失败的不算"已读")
      - 路径取 arguments.path (兼容 filepath 键), expanduser 归一 + 去重
      - 按时间正序收集, 超过 _TOUCHED_FILE_CAP 只保留最近 N 条 (防撑爆 <partial> XML)
      - 纯函数, 无副作用, 永不抛 (空/坏数据 → 空列表)
    """
    # 2026-10-20: 补 MCP filesystem 的读工具 — 实测子代理会挑 `read_text_file`
    # (MCP) 而不是内置 `read_file`, 只认内置名会让断点对一半的执行视而不见。
    _TOUCH_NAMES = ("read_file", "write_file", "edit_file", "read_text_file")
    _TOUCHED_FILE_CAP = 30
    seen: list = []
    seen_set: set = set()
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call", {}) or {}
        if tc.get("name", "") not in _TOUCH_NAMES:
            continue
        args = tc.get("arguments", {})
        if isinstance(args, str):
            try:
                args = safe_parse_json(args) or {}
            except Exception:
                args = {}
        if not isinstance(args, dict):
            continue
        p = str(args.get("path") or args.get("filepath") or "").strip()
        if not p:
            continue
        p = os.path.expanduser(p)
        if p in seen_set:
            continue
        seen_set.add(p)
        seen.append(p)
    if len(seen) > _TOUCHED_FILE_CAP:
        seen = seen[-_TOUCHED_FILE_CAP:]
    return seen


def _touched_file_split(ctx) -> dict:
    """L1 交接卡 — 把已触达文件按 读/写 拆开 (did_read / did_write)。

    与 _touched_file_paths 平行 (那个保持扁平混合清单, 回归测试锁死, 不改):
    本函数只多一层"读/写分流", 复用完全相同的收集规则 — 只取 success=True 的
    read_file/write_file/edit_file, 路径取 arguments.path (兼容 filepath 键),
    expanduser 归一 + 按清单各自去重, 每清单封顶最近 N 条, 纯函数永不抛
    (空/坏数据 → 两个空列表)。零 LLM 成本, 纯机械。

    返回 {"did_read": [...], "did_write": [...]}:
      - did_read  : 成功的 read_file 路径
      - did_write : 成功的 write_file / edit_file 路径
    主代理拿它知道"子代理实际读了啥/写了啥", 据此接上而非从头重做。
    老会话 (无本数据源) 由 spawn._partial_files_split 回落两个空列表 (诚实, 不臆测)。
    """
    # 2026-10-20: 与 _touched_file_paths 同步补 MCP 读工具 (两个函数规则必须一致)
    _READ_NAMES = ("read_file", "read_text_file")
    _WRITE_NAMES = ("write_file", "edit_file")
    _SPLIT_CAP = 30
    read_seen: list = []
    read_set: set = set()
    write_seen: list = []
    write_set: set = set()
    for r in getattr(ctx, "tool_results", None) or []:
        if not (r or {}).get("success"):
            continue
        tc = (r or {}).get("tool_call", {}) or {}
        name = tc.get("name", "")
        if name not in _READ_NAMES and name not in _WRITE_NAMES:
            continue
        args = tc.get("arguments", {})
        if isinstance(args, str):
            try:
                args = safe_parse_json(args) or {}
            except Exception:
                args = {}
        if not isinstance(args, dict):
            continue
        p = str(args.get("path") or args.get("filepath") or "").strip()
        if not p:
            continue
        p = os.path.expanduser(p)
        if name in _READ_NAMES:
            if p not in read_set:
                read_set.add(p)
                read_seen.append(p)
        else:
            if p not in write_set:
                write_set.add(p)
                write_seen.append(p)
    if len(read_seen) > _SPLIT_CAP:
        read_seen = read_seen[-_SPLIT_CAP:]
    if len(write_seen) > _SPLIT_CAP:
        write_seen = write_seen[-_SPLIT_CAP:]
    return {"did_read": read_seen, "did_write": write_seen}


def _persist_step_checkpoint(ctx) -> bool:
    """P0-1 步骤级断点 (2026-10-20, deerflow 复盘) — 每步把已触达文件落盘。

    根因: `files_touched` 过去只在**轮末**写 (run_react 轮末 checkpoint)。
    一轮上限 15 步、每步一次 LLM 往返 (实测 20-25s, 含 429 退避) → 一轮轻松
    超过 300s; 外层 hard-timeout 在**轮中**掐断时, 轮末写点从未执行,
    partial 里 `files_read=[]`。实测 4 个子代理读了 20 个文件, 断点全是空,
    主代理看到"什么都没干", `-c` 续接也只能从头再来。

    本函数在**每次工具批之后**调用: 清单没变化就不重复写盘 (幂等 + 省 IO)。
    只对子代理生效 (`_is_subagent`), 主代理无 SubagentSession 可写。

    Returns: 真写了返回 True (测试/观测用)。
    """
    if not getattr(ctx, "_is_subagent", False):
        return False
    try:
        paths = _touched_file_paths(ctx)
        split = _touched_file_split(ctx)
        # 追加式合并 (2026-10-20 二轮, 断点被压缩擦掉的根因):
        # 上下文压缩 (L1a/滑窗) 会裁剪 `ctx.tool_results`, 下一批算出来的 paths
        # 可能变短甚至为空 —— 旧实现直接覆盖, 等于把已经落盘的断点**擦掉**。
        # 实测 run6: 4 个子代理里 1 个明明读了 5 个路径, 快照却变成 0 条。
        # 断点语义本就是"碰过哪些文件"(append-only), 合并即可, 永不缩短。
        _cap = 30
        all_paths = list(getattr(ctx, "_ckpt_all", None) or [])
        for _p in paths:
            if _p not in all_paths:
                all_paths.append(_p)
        all_paths = all_paths[-_cap:]
        ctx._ckpt_all = all_paths
        merged = getattr(ctx, "_ckpt_split", None) or {"did_read": [], "did_write": []}
        for _k in ("did_read", "did_write"):
            _cur = list(merged.get(_k) or [])
            for _p in split.get(_k) or []:
                if _p not in _cur:
                    _cur.append(_p)
            merged[_k] = _cur[-_cap:]
        ctx._ckpt_split = merged
        _prev = (
            getattr(ctx, "_ckpt_touched", None),
            getattr(ctx, "_ckpt_split_written", None),
        )
        if (all_paths, merged) == _prev:
            return False
        from .subagent.spawn import persist_subagent_checkpoint as _persist

        _sid = str(
            getattr(ctx, "session_id", "") or getattr(ctx, "_session_id", "") or ""
        )
        _ok = _persist(
            _sid,
            rounds_done=int(getattr(ctx, "react_depth", 0) or 0),
            # 2026-10-30: 真实步数 — 一轮内烧完预算被掐时 react_depth 恒 0 (实跑 6 步)
            steps_done=len(getattr(ctx, "tool_results", None) or []),
            files_touched=all_paths,
            files_touched_split=merged,
        )
        # 诊断 (2026-10-20 二轮): 写盘失败过去完全静默 → 现场只能看到"读了 20 个
        # 文件但断点全空", 无法判断是"没读到路径"还是"session 找不到"。
        if not _ok:
            logger.warning(
                "步骤断点写入失败: sid=%r paths=%d (SubagentSession 不在管理器内)",
                _sid,
                len(all_paths),
            )
        else:
            logger.info("步骤断点写入: sid=%s paths=%d", _sid, len(all_paths))
        ctx._ckpt_touched = list(all_paths)
        ctx._ckpt_split_written = dict(merged)
        return True
    except Exception as _e:
        logger.warning("步骤断点异常: %s", _e)
        return False


# ═══════════════════════════════════════════════════════════════
# 方案⑦: 产出型任务判定 — LLM 增强 + 关键词兜底 (单一来源)
# ═══════════════════════════════════════════════════════════
# 根因: _PRODUCTION_KEYWORDS 词表启发式, LLM 换个说法 (帮我整一份 xx / 搞个 xx)
# 就漏判产出型 → 五道闸门整条失效 → 假完成。LLM 结构化判定是"增强不是依赖":
# LLM 失败/超时/非 yes → 降级纯关键词 (现状行为, 不回归), 绝不阻塞主流程。

_LLM_PRODUCTION_PROMPT = (
    "判断下面这个任务是否要求 Agent 产出文件/报告/代码等交付物 (不是纯问答)。"
    "只回答一个词: 是 或 否。不要解释。\n\n任务: "
)


def _is_production_task(ctx) -> bool:
    """产出型任务判定 — 单一来源。

    有 running loop (主循环内同步纯函数被调用) → 关键词降级 (asyncio.run 已在
    跑 loop 内会崩, run_until_complete 死锁风险, 故不桥接);
    无 running loop (纯函数同步路径) → asyncio.run 桥接 LLM 增强判定。
    """
    try:
        asyncio.get_running_loop()
        return _is_production_task_sync(ctx)
    except RuntimeError:
        pass
    try:
        return asyncio.run(_is_production_task_impl(ctx))
    except Exception:
        return _is_production_task_sync(ctx)


# 2026-11-01 BOT 大圈: 唤醒任务拼接体第一块「群消息」的块头标记。
# 单一来源 = core/group/delivery.py 的 WAKE_TASK_MARK（build_wake_task 用它开块）；
# 惰性 import 取它，取不到回落字面量 —— 群模块不可用绝不挡主流程（字面量漂移
# 由 tests/regress/test_regress_group_wake_text_answer_gate.py 两端锁死）。
_WAKE_TASK_MARK_FALLBACK = "## 群消息（BOT 大圈）"


def _wake_user_task(text: str) -> str:
    """BOT 大圈唤醒任务拼接体 → 只取群消息正文（用户原任务）。

    delivery.build_wake_task 的拼接顺序是 [群消息块, 账本上下文块, 硬约束块] ——
    后两块是**脚手架**，不许参与产出型分类：账本行「最近完成的工作是…交付与
    验证（产物位于 …/目录文件清单.md）」、约束句「把结论写在正文里」都会命中
    `_PRODUCTION_KEYWORDS`（写/文件/输出…），对话型唤醒被误判产出型 → 聊天回复
    被零交付完成门拦成「⚠️ 未完成：没有交付物写入记录」（2026-11-01 E2E 现场）。
    与续接脚手架"输出"命中事故（本文件 _classification_task docstring）同坑。
    未命中 → 原样返回（永不返回空串）。
    """
    t = str(text or "")
    try:
        from core.group.delivery import WAKE_TASK_MARK as _mark
    except Exception:  # noqa: BLE001
        _mark = _WAKE_TASK_MARK_FALLBACK
    i = t.find(_mark)
    if i < 0:
        return t
    # 下一块块头 "## …" 为止（original_task 会把换行塌成空格, "## " 两种形态都命中）
    j = t.find("## ", i + len(_mark))
    seg = (t[i:j] if j > i else t[i:]).strip()
    return seg or t


def _classification_task(ctx) -> str:
    """任务**分类**（产出型 / 分析型）只看用户原任务，不看续接脚手架。

    2026-10-27 真机 (会话 ed172991): `-c` 续接一个纯问答任务
    「搜索百度热搜，列出前三条标题」，模型答出来了，收尾却记成
    `idle_round_limit`（无进展停住）、还被列回清单。根因: 续接块的硬约束里有一句
    "确需某条工具**输出**原文时…"，"输出"命中 `_PRODUCTION_KEYWORDS` →
    被当成"要产出交付物" → 逼它写文件 → 写不出来 → 判无进展。
    与 completion_contract 的元数据误判同一类: 脚手架不许冒充任务要求。
    """
    text = str(getattr(ctx, "task_description", "") or "")
    # 2026-10-28 真机 (`/task "只回答一个字：好。不要调用任何工具"`): 子代理的
    # task_description 是 **persona 提示词 + 用户任务** 的拼接体, 里面写满了
    # write / create / generate / report / output → 纯问答任务被 100% 判成"产出型",
    # 完成门逼它写文件, 写不出 (或不肯违背指令) → 零交付驳回, 用户拿不到答案。
    # `_goal_anchor` 是 spawn 传入的**原始任务** (非拼接体), 分类必须看它。
    _anchor = str(getattr(ctx, "_goal_anchor", "") or "").strip()
    if _anchor:
        text = _anchor
    # 2026-11-01 BOT 大圈唤醒: 唤醒轮的 task_description/goal_anchor 是拼接体
    # （群消息 + 账本上下文 + 硬约束），后两块是脚手架 —— 产出型分类只看群消息
    # 正文，脚手架词（落盘/交付/文件）不许冒充任务要求（_wake_user_task 根因注）。
    try:
        from core.memory.task_continuation import original_task

        text = original_task(text) or text
    except Exception:
        pass
    # 2026-11-03（run 1793680085 同批）: SharedBus 的「📋 其他 Agent 已有成果」
    # 摘要里写着 交付/文件/验证 —— 那会把这轮**分析型**任务带偏成产出型，逼它写
    # 文件；同一块内容也已经在误导契约与自测门（第 8 项）。分类同样只认本节点正文。
    text = strip_agent_scaffold(text)
    return _wake_user_task(text)


def _compose_llm_messages(ctx, pending, turn_msgs=None) -> list:
    """组装本步 LLM 输入：system → 当前 user（内嵌 <之前的对话>）→ 本轮流水。

    2026-11-01 网页现场根治点：历史**不能**追加在当前用户消息之后。
    `sessions/<sid>.json` 的尾巴常是"【系统观察】任务已完成，请直接调用
    update_goal(complete) 结束"这种**写给模型的指令**，旧实现把它排在
    "搜索百度热搜。"之后 → 模型服从最后读到的那句，整轮没做搜索。
    整形规则单一来源 = `turn_context.py`（与 CLI 2026-10-22 同款护栏）。

    `pending` 是 `[system, user]` 两个 dict（`ctx._pending_messages`）：
    system 那一条**按引用**放进返回列表，后续对 `messages[0]["content"] +=`
    的追加（RAG / plan / 摘要）才不会被拆成两份状态。
    """
    system_msg = pending[0] if pending else {"role": "system", "content": ""}
    user_msg = pending[1] if len(pending) > 1 else {"role": "user", "content": ""}
    try:
        from .turn_context import assemble_messages, wrap_current_task

        prior = str(getattr(ctx, "_prior_turn_block", "") or "")
        wrapped = wrap_current_task(str(user_msg.get("content") or ""), prior)
        out = assemble_messages(
            str(system_msg.get("content") or ""), wrapped, turn_msgs
        )
        out[0] = system_msg  # 复用同一对象，RAG 追加同步到 _pending_messages
        return _apply_vision_parts(out)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"跨回合消息组装失败(降级为无历史): {e}")
        msgs = [system_msg, dict(user_msg)]
        msgs.extend(list(turn_msgs or []))
        return _apply_vision_parts(msgs)


# ── 2026-11-06 视觉能力面 ────────────────────────────────────────────
# read_file 图片分支 (tool_registry._image_read_result) 把 base64 挂进
# tool 历史条目的 `_image` 键 (不进正文)。组 LLM 消息这一刻按 provider
# 档案的 supports_vision 决定:
#   支持 → content = [text part, image_url data URL part] (OpenAI 兼容端点)
#   不支持 → 正文追加降级说明 (文件信息仍在; 换支持视觉的模型后重读即生效)
# 历史条目本身不改 (只改 messages 里的拷贝) → 会话 JSON 落盘不带 b64。

_VISION_DEGRADE_NOTE = (
    "\n⚠️ 该图片已读取但当前 provider 不支持视觉识别, 图片无法送入模型, "
    "上面只有文件信息 (路径/格式/尺寸)。需要真正看图时先 /model 切到支持视觉的"
    "模型 (如 agnes) 再 read_file 该文件。"
)


def _tool_result_image_metadata(result: dict) -> dict:
    """从工具执行结果抽 read_file 图片分支的 metadata.image (唯一结构化出口)。

    非图片结果 / 缺 base64 → 返回 {}, 调用方据此不挂 _image 键。
    """
    try:
        hres = result.get("result")
        if not isinstance(hres, dict):
            return {}
        img = (hres.get("metadata") or {}).get("image")
        if (
            not isinstance(img, dict)
            or not isinstance(img.get("base64"), str)
            or not img["base64"]
        ):
            return {}
        return {
            k: img[k]
            for k in ("path", "mime", "width", "height", "size_bytes", "base64")
            if k in img
        }
    except Exception:
        return {}


def _observation_result_text(result) -> str:
    """从 observation 的 result 里提取给 LLM 的真实正文文本 (2026-12-18)。

    result 形态 (来自 tool_result.ok/err):
      - dict {"ok":True, "data":"正文..."} → 取 data
      - dict {"error":"..."} / 其它 dict → 取 data/content/output 或拼关键字段
      - str → 原样
      - None / 空 → ""

    只做"提取", 截断由上游 _truncate_tool_content 与工具层 spill 负责, 这里不重复砍。
    """
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("data", "content", "output", "text", "result"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val
        # 无已知文本字段: 不把整个 dict repr 塞给 LLM (噪声), 返回空走 summary
        return ""
    return ""


def _apply_vision_parts(messages: list) -> list:
    """把 tool 消息里挂 `_image` 键的图片注入 LLM 输入 (原地改 messages)。

    无 `_image` 的条目原样保留; 命中条目换成拷贝 (历史 dict 不被改写)。
    provider 能力查询失败按不支持处理 (保守: 不发 image part 进未知端点)。

    2026-12-14: 处理 ObservationMessage (role="observation") —— 转为标准 tool 消息格式供 LLM 理解。
    2026-12-16: 两段式改造补断尾 (7dd090c5 回归, 真机抓现): 第二遍写回
    converted[i]、尾 return converted (旧尾写回 messages + return messages,
    无图片时转换成果被整体丢弃, 原始 observation 上网 400); obs 条目
    的 _image 键随转保留 (此前带图 obs 的图被静默丢)。
    """
    capable = False
    try:
        from core.engine.llm_backend import get_llm_router

        capable = bool(get_llm_router().supports_vision())
    except Exception:
        capable = False

    # First pass: convert ObservationMessage to standard tool message format
    converted = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "observation":
            # Convert structured observation to standard tool message for LLM
            content = m.get("content")
            if isinstance(content, dict):
                # Build a concise text summary for the LLM
                tool_name = content.get("tool", "unknown")
                success = content.get("success", False)
                summary = content.get("summary", "")
                error = content.get("error")
                tool_call_id = m.get("tool_call_id", f"call_{tool_name}_{int(time.time() * 1000) % 1000000}")

                if success:
                    # 2026-12-18 (oil-pipe 900de45f 真机病根): 必须把工具真实结果
                    # 带进 LLM tool 消息, 不能只发 summary。旧实现只发
                    # "[Tool: read_file] 数据获取成功", 正文(result.data)全丢在
                    # observation 历史里 → LLM 只看到状态行 → agent 推断"正文被吞"。
                    # 取 result 里的真实正文; 空/非文本时退回 summary (不回归)。
                    try:
                        _full = _observation_result_text(content.get("result"))
                    except Exception:
                        _full = ""
                    text_content = f"[Tool: {tool_name}] {_full or summary}"
                else:
                    text_content = f"[Tool: {tool_name} ERROR] {error or summary}"

                # 2026-12-16: obs 条目若挂了 _image (read_file 图片分支), 随转保留,
                # 第二遍图片处理照常命中 (旧两版都会把带图 obs 静默丢图)
                _new = {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": text_content,
                }
                if m.get("_image"):
                    _new["_image"] = m["_image"]
                converted.append(_new)
            else:
                # Fallback: just use content as string
                _new = {
                    "role": "tool",
                    "tool_call_id": m.get("tool_call_id", "call_unknown"),
                    "content": str(content),
                }
                if m.get("_image"):
                    _new["_image"] = m["_image"]
                converted.append(_new)
        else:
            converted.append(m)

    # Second pass: handle vision parts
    for i, m in enumerate(converted):
        img = m.get("_image") if isinstance(m, dict) else None
        if not (isinstance(img, dict) and img.get("base64")):
            continue
        nm = dict(m)
        nm.pop("_image", None)
        text = str(nm.get("content") or "")
        if capable:
            mime = img.get("mime") or "image/png"
            nm["content"] = [
                {"type": "text", "text": text},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{img['base64']}"},
                },
            ]
        else:
            info = " / ".join(
                str(x)
                for x in (
                    img.get("path"),
                    img.get("mime"),
                    (
                        f'{img.get("width")}×{img.get("height")}'
                        if img.get("width")
                        else None
                    ),
                    (
                        f'{img.get("size_bytes")}B'
                        if img.get("size_bytes") is not None
                        else None
                    ),
                )
                if x not in (None, "")
            )
            nm["content"] = (
                text + _VISION_DEGRADE_NOTE + (f" (文件: {info})" if info else "")
            )
        converted[i] = nm
    return converted


def _turn_only_history(ctx) -> list:
    """本轮流水（跨回合历史已压成 `_prior_turn_block`，不再进 messages）。"""
    try:
        from .turn_context import split_turn_history

        _, turn = split_turn_history(
            getattr(ctx, "_conversation_history", None),
            int(getattr(ctx, "_turn_history_start", 0) or 0),
        )
        return turn
    except Exception:  # noqa: BLE001
        return list(getattr(ctx, "_conversation_history", None) or [])


def _load_session_history(ctx, task_description, session_file: str) -> None:
    """C10 墓碑 (2026-11-18): sessions-JSON 壳 bootstrap 退役 — no-op, 签名保留。

    会话流水（含子代理会话）唯一真相源是 JSONL 账本: 跨回合回放走 C4 账本侧注入
    （`_maybe_restore_memory_block` → restore_session），续接链
    （task_continuation: 账本 → SQLite → 壳）里壳只留作老会话兼容读口。
    回滚 = 恢复旧函数体（读 `<sid>.json` → `ctx._conversation_history` +
    `_turn_history_start` + `build_summary_fold_block`/`build_prior_block`
    整形 `ctx._prior_turn_block`）。

    退役后 `ctx._conversation_history` 保持 RunContext 构造时的空列表（本 run
    流水原地累积）; `_turn_history_start` 未设 → 各消费点 getattr 默认 0
    （split_turn_history 取全量, 即"全部是本回合"）; `_prior_turn_block`
    未设 → `_compose_llm_messages` getattr 默认 ""。均安全。
    """
    del task_description, session_file  # 签名保留（调用点 6776 不变）, 参数不再使用
    return


def _last_assistant_text(ctx) -> str:
    """取对话历史里最后一条**非空** assistant 正文 (兼容 content 为分段列表)。

    2026-10-28: 完成门驳回时, 旧代码把 `ctx.final_answer` 直接写成"给模型看的
    指令文本", 模型真正说过的话被丢掉 —— 用户屏幕上看到的是系统话术。
    """
    for msg in reversed(list(getattr(ctx, "_conversation_history", []) or [])):
        if not isinstance(msg, dict) or str(msg.get("role")) != "assistant":
            continue
        c = msg.get("content")
        if isinstance(c, str):
            t = c.strip()
        elif isinstance(c, list):
            t = "".join(
                str(p.get("text") or "")
                for p in c
                if isinstance(p, dict) and p.get("type") == "text"
            ).strip()
        else:
            t = ""
        # 不把系统自己的驳回话术当成"模型的答案"回放
        if t and not t.startswith(_GATE_NUDGE_PREFIXES):
            return t
    return ""


def _is_production_task_sync(ctx) -> bool:
    """纯关键词产出型判定 — LLM 降级路径 + async 循环内同步调用路径。

    行为与现状一致: 关键词命中 (非否定句) → True。绝不阻塞主流程。
    """
    task_text = _classification_task(ctx).lower()
    if _task_forbids_file_output(task_text):
        return False
    # 2026-11-11: 否定语境过滤 (「不要改写」不再误判产出型), 单一来源 _production_hits_unnegated
    return _production_hits_unnegated(task_text)


async def _is_production_task_impl(ctx) -> bool:
    """方案⑦ 单一来源实现 (async): 关键词命中 → True (缓存); 未命中且任务 ≥20 字
    → LLM 结构化判定 (8s 超时, 失败降级关键词路径), 绝不阻塞主流程。"""
    task_text = _classification_task(ctx).strip()
    _key = task_text[:300]
    _cache = getattr(ctx, "_production_cache", None)
    if _cache is None:
        _cache = {}
        ctx._production_cache = _cache
    if _key in _cache:
        return _cache[_key]

    _lower = task_text.lower()
    if _task_forbids_file_output(_lower):
        _cache[_key] = False
        return False
    _neg = any(n in _lower for n in _PROD_NEGATIONS)
    _kw_hit = (not _neg) and _production_hits_unnegated(_lower)
    if _kw_hit:
        _cache[_key] = True
        return True
    # 2026-12-14: 操作型/咨询型任务即使≥20字也不交给 LLM 二次反判（否则
    # "怎么打开前后端" 会被 LLM 重新判成产出型，复活误判）。
    if _task_is_operational(_lower):
        _cache[_key] = False
        return False

    if len(task_text) < 20:
        _cache[_key] = False
        return False
    try:
        from core.engine.llm_backend import get_llm_router

        router = get_llm_router()
        if not router or not router.is_available():
            _cache[_key] = False
            return False
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": _LLM_PRODUCTION_PROMPT + task_text[:500]}],
                temperature=0,
                max_tokens=10,
            ),
            timeout=8.0,
        )
        _ans = str(resp).strip().lower() if resp else ""
        _is_prod = (
            _ans.startswith("是") or _ans.startswith("yes") or _ans.startswith("y")
        )
        _cache[_key] = _is_prod
        return _is_prod
    except Exception:
        _cache[_key] = False
        return False


# ── 数据 grounding 完成门（反假完成 · 循环内）──────────────────────────
# 根因 (2026-09-21 GitHub 任务事故): 报告类任务写交付物时不引用实抓数据
# (自造/泛化), 事后 P0-prodgate 只兜"零交付+问句收尾"。本门在
# _postcondition_gate 每个"允许退出"释放点先校验: 任务实抓到了具体条目,
# 但交付物(答案/已写文件)一个都没引用 → 判"未完成", 注入纠正指令继续循环。
_DATA_ITEM_NAME_KEYS = ("full_name", "name", "title", "repo", "login", "slug")
_DATA_ITEM_LIST_KEYS = ("items", "results", "data", "hits", "entries", "repos")


def _extract_fetched_item_names(ctx) -> list:
    """从成功的 fetch_url 结果里提取"实抓到的具体条目名"（去重保序）。

    来源（按序）:
      1) JSON 投影/热搜编号行: "1. full_name=owner/repo | ..." / "1. 热搜词 (热度:N)"
      2) 原始 JSON 数组 / items 字段（旧格式兜底）
    一个都没提取到 → []（调用方对无数据抓取的任务自动 no-op）。
    """
    from core.multi_agent_v2.tools.tool_result import from_handler as _fmt_res

    names: list = []
    seen = set()

    def _push(tok):
        tok = str(tok).strip()
        if len(tok) > 2 and len(tok) <= 80 and tok not in seen:
            seen.add(tok)
            names.append(tok)

    for r in getattr(ctx, "tool_results", None) or []:
        if not r.get("success"):
            continue
        tc = r.get("tool_call", {}) or {}
        if tc.get("name") not in ("fetch_url", "web_search"):
            continue
        text = str(_fmt_res(r.get("result", "")) or "")
        # 1) 编号行（JSON 投影 / 热搜列表）— "N. full_name=x | ..." 取 N. 后首 token,
        #    剥 "key=" 前缀与行内残尾（热度/pipe 分隔）
        for m in re.finditer(r"(?:^|\n)\s*\d+[\.、]\s*([^\n]+)", text):
            tok = m.group(1).strip()
            if "=" in tok and tok.split("=", 1)[0].strip() in _DATA_ITEM_NAME_KEYS + (
                "description",
                "summary",
            ):
                tok = tok.split("=", 1)[1]
            tok = tok.split(" | ")[0].split("(")[0].split("（")[0].strip()
            _push(tok)
            # 2026-12-03 发现⑧/数据引用门: 编号行 "N. number=23502 | title=…" 的
            # key 不在已知元组时旧逻辑不剥前缀 → token 存成 "number=23502"，交付物里
            # 的 "#23502"/"issues/23502" 全匹配不上 → 循环内拒收空转（S1 t0 49 轮根因）。
            # 归一：凡是仍带 "key=value" 的 token，额外把 value 本身也注册——纯数值
            # 可直接被交付物的 "#23502"/"23502"/"issues/23502" 子串命中。
            if "=" in tok:
                _val = tok.split("=", 1)[1].strip()
                if _val:
                    _push(_val)
        # 2) 原始 JSON 兜底（旧行为结果没走投影时）
        if not names:
            # 2a) 热搜/榜单列表行 "  词 (热度:N)"（_handle_fetch_url 热搜预览格式）
            if "热搜" in text or "榜单" in text:
                for m2 in re.finditer(r"^\s{2,}([^\s(（\n]+)", text, re.M):
                    tok2 = m2.group(1).strip()
                    if tok2.startswith(".") or "共" in tok2:
                        continue
                    _push(tok2)
                if names:
                    continue
            s = text.strip()
            if s.startswith("[") or s.startswith("{"):
                try:
                    parsed = json.loads(s)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict):
                    for k in _DATA_ITEM_LIST_KEYS:
                        if isinstance(parsed.get(k), list):
                            parsed = parsed[k]
                            break
                if isinstance(parsed, list):
                    for item in parsed[:50]:
                        if not isinstance(item, dict):
                            _push(item)
                            continue
                        for k in _DATA_ITEM_NAME_KEYS:
                            v = item.get(k)
                            if isinstance(v, str) and 2 < len(v) <= 80:
                                _push(v)
                                break
    return names


def _deliverable_text(ctx) -> str:
    """交付物文本: final_answer + 成功的 write_file/edit_file 写入内容（供数据引用校验）。"""
    parts = [str(getattr(ctx, "final_answer", "") or "")]
    for r in getattr(ctx, "tool_results", None) or []:
        if not r.get("success"):
            continue
        tc = r.get("tool_call", {}) or {}
        if tc.get("name") not in ("write_file", "edit_file"):
            continue
        args = tc.get("arguments", {}) or {}
        # 2026-12-03: edit_file 实际参数是 old_string/new_string（tool_registry
        # _handle_edit_file），旧口径只认 content/new_text → agent round 32 用
        # edit_file 把字面量补进交付物的自救对门不可见。补 new_string 证据面。
        content = args.get("content") or args.get("new_text") or args.get("new_string") or ""
        if content:
            parts.append(str(content)[:200_000])
    return "\n".join(p for p in parts if p).lower()


def _deliverable_disk_text(ctx) -> str:
    """最后一次成功 write_file/edit_file 的目标路径, 盘上现读 ≤100KB（数据引用门自复核扩展证据）。

    2026-12-03 发现⑧: 治 "agent 明明把实抓编号写进了交付物文件, 但 _deliverable_text
    只吃工具参数(content/new_string)+final_answer, 而多轮/上下文压缩后这些参数已不在
    tool_results 里 → 门误判没引用"。读最后一次写路径的盘上真身是最终交付物本身 ——
    编号若真写进去了, 这里一定能读到。读不到 / 非文件 / 异常 → 返回空串（不影响主门）。
    """
    path = ""
    for r in reversed(getattr(ctx, "tool_results", None) or []):
        if not r.get("success"):
            continue
        tc = r.get("tool_call", {}) or {}
        if tc.get("name") in ("write_file", "edit_file"):
            path = str((tc.get("arguments") or {}).get("path", "")).strip()
            if path:
                break
    if not path:
        return ""
    try:
        apath = os.path.expanduser(path)
        if not os.path.isfile(apath):
            return ""
        with open(apath, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read(100_000)
    except Exception:
        return ""


def _append_gate_event(ctx, ev: dict) -> None:
    """数据引用门事件记账（仿 ctx._tool_timeouts）: 拒收 / 自复核放行留痕, 供
    _collect_output_evidence → LoopManager → /goal status + Hermes 报告统计。

    rejected 只留末次快照（49 轮拒收不灌满事件池）; 其它事件追加; 全池上限 50。
    """
    evs = getattr(ctx, "_gate_events", None)
    if evs is None:
        evs = []
        ctx._gate_events = evs
    if ev.get("kind") == "rejected" and evs and evs[-1].get("kind") == "rejected":
        evs[-1] = ev
    else:
        evs.append(ev)
    if len(evs) > 50:
        del evs[: len(evs) - 50]


def _data_reference_gate(ctx) -> tuple:
    """循环内反假完成门 — 纯函数 + ctx 副作用（注入 forced_instructions）。

    方案⑦: 内部产出型判定走 _is_production_task — 有 running loop 时桥接 LLM
    增强判定 (asyncio.run 一次性跑, 8s 上限), 无 loop 纯函数路径降级关键词。

    Returns (blocked, instruction):
      blocked=False → 放行（无数据抓取任务 / 交付物已引用实抓数据 / 非主代理）
      blocked=True  → 已清 final_answer、注入纠正指令、标记 ctx._data_ref_blocked,
                      调用方必须继续循环（in-loop gate, 不再事后诊断）
    """
    if getattr(ctx, "_is_subagent", False):
        return False, ""
    # 2026-11-27 规划模式白名单: 规划模式不产出「交付物」(产物是 plans/<sid>.md),
    # 数据 grounding 判定不适用 → 直接放行, 完成门由 plan_mode_completion_gate 接管。
    if getattr(ctx, "plan_only_mode", False):
        return False, ""
    names = _extract_fetched_item_names(ctx)
    # 条目名粘性缓存: context_budget 压缩会改写/摘要最旧 tool_results, fetch 载荷
    # 被抹掉后提取为空会让本门误放行 (b1 守卫复现: depth1 names=15 拒收 → 压缩
    # → depth2 names=0 放行 → goal-round 把 idle 文本当最终答案)。
    # 合并保留历史条目名; 解除拒收只能靠"交付物真正命中引用", 不能靠"看不见数据"。
    _cached_names = list(getattr(ctx, "_data_ref_names_cache", None) or [])
    if names or _cached_names:
        # 2026-12-03 发现⑧: 修门前写入的旧式粘性缓存可能残留未归一的 "number=23502"
        # （-c 续接 / 压缩回放）→ 合并时对 "key=digits" 前缀剥掉，防旧残留再误拦。
        def _strip_kv(_t):
            _s = str(_t)
            return _s.split("=", 1)[1] if re.match(r"^[\w]+=", _s) else _s

        _cached_norm = [_strip_kv(c) for c in _cached_names]
        ctx._data_ref_names_cache = list(dict.fromkeys(_cached_norm + names))
        names = ctx._data_ref_names_cache
    if not names:
        return False, ""
    # 方案⑦: 产出型判定走单一来源 _is_production_task (LLM 增强 + 关键词兜底),
    # 治"LLM 换个说法 (帮我整一份 xx) 就漏判产出型 → 数据 grounding 门整条失效"。
    # 注: _postcondition_gate 是同步纯函数, 通常从 async 主循环内调用 → 此时
    # 有 running loop, 走关键词降级路径 (LLM 增强不可得, 行为与现状一致, 不回归)。
    _is_production = _is_production_task(ctx)
    if not _is_production:
        return False, ""
    hay = _deliverable_text(ctx)

    def _build_instr() -> str:
        _show = ", ".join(names[:5]) + ("…" if len(names) > 5 else "")
        _deliv_path = ""
        for r in reversed(getattr(ctx, "tool_results", None) or []):
            if not r.get("success"):
                continue
            tc_ = r.get("tool_call", {}) or {}
            if tc_.get("name") in ("write_file", "edit_file"):
                _deliv_path = str((tc_.get("arguments") or {}).get("path", "")).strip()
                if _deliv_path:
                    break
        _act = (
            f"请再次调用 write_file 改写 {_deliv_path}"
            if _deliv_path
            else "请立即调用 write_file 写入交付物文件"
        )
        return (
            f"⚠️ 完成门拒收（数据 grounding）: 任务已实抓 {len(names)} 个具体数据条目"
            f"（{_show}），但当前交付物（答案/已写文件）没有引用任何一个实抓条目 — 判为未完成。\n"
            f"{_act}，把上述实抓条目（具体名称/链接/数据）引用进交付物（如新增『数据来源』章节逐条列出），"
            f"改完再调用 update_goal(action='complete') 声明完成；"
            f"缺哪些数据就只补抓哪些，不要从头重做。"
            f"不要只输出文字解释，必须真正改写文件。"
        )

    if not hay:
        if getattr(ctx, "_data_ref_blocked", False):
            # 粘性拒收: 已拒收后交付物文本被上下文压缩清空 ≠ 校验通过 —
            # 维持拒收并重注入纠正指令, 直到某轮 hay 可见且真正命中引用
            ctx.forced_instructions = _build_instr()
            ctx.final_answer = ""
            logger.warning(
                "Data-reference gate: 交付物文本不可见（上下文压缩）且此前已拒收 → 维持拒收",
            )
            return True, ctx.forced_instructions
        return False, ""

    def _hit(n):
        nl = n.lower()
        if nl in hay:
            return True
        # owner/repo 风格条目: 报告里常只写 repo 短名
        tail = nl.rsplit("/", 1)[-1]
        return len(tail) > 3 and tail in hay

    if any(_hit(n) for n in names):
        ctx._data_ref_blocked = False  # 最新一次校验通过 → 清掉历史拦截标记
        return False, ""

    # 2026-12-03 (用户拍板哲学: 门拒收时按实际情况复核一遍 → 发现门自己判错就放行并修门):
    # 主匹配 _hit 只用「条目名整串 + owner/repo 尾」子串, 对 "number=23502" 这类编号行太窄
    # —— 交付物写的是 "#23502"/"issues/23502", 整串 "number=23502" 匹配不上。置拒收前用
    # 「归一标识 + 扩展证据(答案 + 交付物文件盘上现读)」再复核一遍: 命中即门误判, 放行留痕;
    # 未命中维持拒收(红线不变: 只有实抓数据的具体标识真进交付物才放)。
    _norm_ids = set()
    for _n in names:
        _nl = str(_n).lower().strip()
        if _nl:
            _norm_ids.add(_nl)
        if "=" in _nl:
            _val = _nl.split("=", 1)[1].strip()
            if _val:
                _norm_ids.add(_val)
                if _val.lstrip("#").isdigit():
                    _norm_ids.add(_val.lstrip("#"))
    _norm_ids.discard("")
    _disk = _deliverable_disk_text(ctx).lower()
    _ext_hay = hay + ("\n" + _disk if _disk else "")
    _recon_hits = []
    for x in _norm_ids:
        if not x:
            continue
        if x.isdigit():
            # 纯数值: 词边界匹配, 防 "23" 撞进 "23502" 之类的偶发子串误放
            if re.search(r"(?<!\d)" + re.escape(x) + r"(?!\d)", _ext_hay):
                _recon_hits.append(x)
        elif x in _ext_hay:
            _recon_hits.append(x)
    if _recon_hits:
        ctx._data_ref_blocked = False
        if str(getattr(ctx, "exit_reason", "") or "") == "data_reference_missing":
            ctx.exit_reason = ""
        _append_gate_event(
            ctx,
            {
                "kind": "misjudgment_self_release",
                "ts": round(time.time(), 2),
                "ids_sample": _recon_hits[:5],
                "names_total": len(names),
                "note": "归一标识命中交付物(答案/盘上文件) → 本次拒收为门误判, 放行",
            },
        )
        logger.warning(
            "Data-reference gate 自复核: 归一标识 %s 命中交付物(答案/盘上文件) → 门误判, 放行(实抓 %d 条目)",
            _recon_hits[:3],
            len(names),
        )
        return False, ""
    _append_gate_event(
        ctx,
        {
            "kind": "rejected",
            "ts": round(time.time(), 2),
            "ids_sample": [str(n) for n in names[:5]],
            "names_total": len(names),
            "note": "主匹配+自复核均未命中 → 维持拒收",
        },
    )
    ctx._data_ref_blocked = True
    if not str(getattr(ctx, "exit_reason", "") or "").strip():
        ctx.exit_reason = "data_reference_missing"
    _instr = _build_instr()
    ctx.forced_instructions = _instr
    ctx.final_answer = ""
    logger.warning(
        "Data-reference gate: 交付物未引用任何实抓条目 (%d 个) → 循环内拒收",
        len(names),
    )
    return True, _instr


# ── 刀5 已移除 (2026-11-13 用户拍板, 58ef4a58 现场) ──
# 旧哨兵「探查无进展 → 强制收尾」(execute_shell ≥8 且 0 写, 按全程累计计数) 在
# 上下文压缩之后误杀: agent 合法重查重读素材, 哨兵却反复注入强制收尾 (现场 4 连,
# 把正在修 03 题的 agent 按头停手)。改为指令引导: 压缩成功后
# context_budget._set_replay_instructions 把「压缩后行为规范」讲给模型 —
# 不从头重做 / 重查重读素材是正常 / 无需向用户提及压缩过程 (对标 OpenCode 的
# 压缩后 checkpoint 引导)。哨兵不再存在, 旧的强制收尾措辞不许回来。
# 守卫: tests/regress/test_regress_explore_no_progress_force_write.py (已迁移为
# 「刀5 移除 + 指令引导」语义; 刀6 有界机制另由 test_regress_explore_no_write_force.py 守卫)


# ── P3 (2026-10-20): 已执行工具事实摘要 (对抗"上下文被压缩/截断 → 重跑同一工具") ──
# 根因 (oil-pipe 复盘): execute_shell 输出 >5000 字符被截断, LLM "没拿到全文" → 换写法
# 重跑 → 又被截断, 25 次触顶; 压缩器 (L1a 清中段 tool 结果 / 滑动窗口摘要) 还会把旧
# 工具结果整段抹掉, LLM 连"我查过什么"都看不见。这里维护一份**轻量事实账** —
# 工具名 + 关键参数 + 成败 + 输出体量 + 全文存档路径, 每轮注入 system, 与压缩解耦。
_DONE_TOOLS_KEEP = 12  # 内存里最多留 12 个不同 (tool, arg)
_DONE_TOOLS_RENDER = 10  # 每轮最多渲染 10 行
_DONE_TOOLS_CHAR_CAP = 1000  # 渲染总长上限 (防抢上下文预算)
_DONE_TOOLS_SKIP = {
    "todo",
    "plan",
    "write_todos",
    "update_goal",
    "search_history",
    "read_agent_history",
    "list_agents",
    "wait_agent",
    "interrupt_agent",
    "followup_task",
}
# 与 tool_result._truncate 的存档提示同源: "完整输出已存档: <绝对路径>"
_SPILL_MARK_RE = re.compile(r"完整输出已存档:\s*<([^>]+)>")


def _done_tool_arg(tool_name: str, arguments) -> str:
    """取该工具"最有辨识度"的一个参数, 作为事实账去重键。"""
    if not isinstance(arguments, dict):
        return ""
    for k in (
        "command",
        "path",
        "file_path",
        "filepath",
        "url",
        "query",
        "pattern",
        "description",
        "session_id",
    ):
        v = arguments.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _record_done_tool(ctx, tool_name: str, arguments, ok: bool, result_text) -> None:
    """把一次工具调用压成一行事实, 供 _render_done_tools 每轮注入。

    只存"做了什么 / 拿到没有 / 全文在哪", 不存正文 — 所以不会跟上下文预算抢空间。
    同一 (tool, arg) 重复出现只累计次数并挪到末尾 (最近做的排最后, 渲染取尾部)。
    """
    if ctx is None or not tool_name or tool_name in _DONE_TOOLS_SKIP:
        return
    arg = _done_tool_arg(tool_name, arguments)
    text = result_text if isinstance(result_text, str) else str(result_text or "")
    m = _SPILL_MARK_RE.search(text)
    spill = m.group(1) if m else ""
    entry = {
        "tool": tool_name,
        "arg": arg[:80],
        "ok": bool(ok),
        "chars": len(text),
        "spill": spill,
    }
    if spill:
        try:
            entry["chars"] = os.path.getsize(spill)
        except Exception:
            pass
    items = getattr(ctx, "_done_tools", None)
    if items is None:
        items = []
        try:
            ctx._done_tools = items
        except Exception:
            return
    key = (entry["tool"], entry["arg"])
    for i in range(len(items) - 1, -1, -1):
        if (items[i].get("tool"), items[i].get("arg")) == key:
            entry["count"] = int(items[i].get("count", 1) or 1) + 1
            # 同一条命令 → 上次的存档路径仍然有效 (写操作会让整个回放桶失效, 不会误留旧路径);
            # 体量取最大值 (截断后文本可能变短, 不能把"完整输出有多大"这个事实弄丢)。
            if not entry.get("spill"):
                entry["spill"] = items[i].get("spill", "")
            entry["chars"] = max(
                int(entry.get("chars") or 0), int(items[i].get("chars") or 0)
            )
            items.pop(i)
            break
    items.append(entry)
    if len(items) > _DONE_TOOLS_KEEP:
        del items[: len(items) - _DONE_TOOLS_KEEP]


def _maybe_restore_memory_block(ctx) -> str:
    """C4 / JSONL 单一真相源 — 切回旧会话时的记忆注入块（每 run 只一次）。

    返回可直接 append 进 system_content 的文本块（restore_session 的
    「JSONL 事件流 + run_state 耐久状态」），不满足门控则返回 ""。

    门控（全部满足才注入）:
      ① react_depth == 0 —— 只首轮，后续轮不重复读盘；
      ② 非子代理（子代理不带主会话的账本历史）；
      ③ 本 run 未注入过（ctx._restore_memory_injected 消费标志，置位后不再读盘）；
      ④ 任务壳**没有** <任务接续>/<恢复会话> 标记 —— 那是 -c / search_history
         的权威续接载体，已有就别再叠一份；
      ⑤ 会话有 id 且 restore_session 非空（全新会话账本空 → 返回 ""，不误伤）。

    失败一律降级为 ""，绝不阻断 LLM 主流程。
    """
    if ctx.react_depth != 0:
        return ""
    if getattr(ctx, "_is_subagent", False):
        return ""
    if getattr(ctx, "_restore_memory_injected", False):
        return ""
    _sid = str(getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or "")
    if not _sid:
        return ""
    _task = str(ctx.task_description or "")
    if any(_mk in _task for _mk in ("<任务接续>", "<恢复会话>")):
        return ""
    _uid = str(getattr(ctx, "user_id", "") or "") or "default_user"
    try:
        from core.memory.task_continuation import restore_session

        block = restore_session(_sid, _uid)
    except Exception:
        block = ""
    ctx._restore_memory_injected = True  # 消费一次：后续轮 / 重入不再读盘
    return block or ""


def _render_done_tools(ctx) -> str:
    """渲染 <done_tools> 事实块; 无记录返回 '' (零回归: 不改空会话的 prompt)。"""
    items = getattr(ctx, "_done_tools", None) or []
    if not items:
        return ""
    lines = []
    for e in items[-_DONE_TOOLS_RENDER:]:
        _arg = (e.get("arg") or "(无参数)")[:80]
        _cnt = int(e.get("count", 1) or 1)
        line = f"- {e.get('tool')} {'✅' if e.get('ok') else '❌'} `{_arg}`"
        if _cnt > 1:
            line += f" ×{_cnt}"
        if e.get("chars"):
            line += f" → {e['chars']}字符"
        if e.get("spill"):
            line += f"，全文: {e['spill']}"
        lines.append(line)
    while lines and sum(len(x) + 1 for x in lines) > _DONE_TOOLS_CHAR_CAP:
        lines.pop(0)  # 保尾部 (最近的事实), 丢最旧的
    if not lines:
        return ""
    return (
        '<done_tools note="本会话已执行过的工具（事实摘要，非全文）。'
        "标『全文』的输出已存档，要细节请用 read_file 按段读存档文件；"
        '禁止换写法重跑同一条命令">\n' + "\n".join(lines) + "\n</done_tools>"
    )


# ── 刀6 (2026-10-11): 探查型无产出强制收尾 ──
# 治 "只探不写": 产出型任务反复 find/ls/read 探查 (execute_shell/search_files/read_file)
# 累计 ≥8 次仍 0 次 write_file + 0 实质文字产出 + 连续多轮无实质进展 →
# 在 idle_round_limit 兜底**之前**注入 forced_instructions 逼它立即写交付物。
# 注入有界 (≤2 次), 超限交还 idle_round_limit 收尾 — 不制造新死循环, 不破坏现有逻辑。
# 与 刀5 的区别: 刀5 只看 execute_shell 且每步都可能注入; 刀6 覆盖三类探查工具,
# 挂在 stall guard 的 _prod_guard 分支 (轮末检查, 早于 idle_round_limit break)。
_EXPLORE_FORCE_TOOLS = ("execute_shell", "search_files", "read_file")
_EXPLORE_FORCE_THRESHOLD = 8
_EXPLORE_FORCE_MAX_INJECTIONS = 2

# ── 后台委派收口 (2026-10-11): 主代理派了后台子代理却"派完自己继续串行探查" ──
# 治 "派了子代理却白派": 主代理调 task(background=True) 后, 没有 wait/汇总闭环,
# 继续自己 read_file/execute_shell 重复子代理已覆盖的探查 → 38 分钟超轮被杀, 产物没接住。
# 对标 codex delivery.rs mailbox: 后台委派后主代理 MUST wait_agent 收结果再汇总。
_BG_WAIT_MAX_INJECTIONS = 2


def _detect_spin_point(ctx) -> str:
    """原地打转检测 (2026-11-10, 小雷考题 05 题反复改 solve_05.py 现场)。

    idle_round_limit 收尾时扫描最近若干轮的 tool_results, 若发现**反复编辑同一文件**
    或**反复执行同一条失败命令**, 返回一段"卡点 + 根因方向"提示, 让下次续接先定位
    根因而非继续同一套改法。纯函数, 只读 ctx, 异常吞掉返回 ""。
    [2026-12-14 永久关闭] 质量门清理：本门只在 stall 已触发后追加一段文字，
    零行为影响。对照 OpenCode 只靠 needsContinuation 终止，不再追加打转提示。
    """
    return ""


def _force_wait_if_bg_pending(ctx) -> bool:
    """后台委派收口 — 主代理已派后台 task 但还没 wait_agent 收结果且仍在探查 → 逼它停手等。

    纯函数副作用只改 ctx.forced_instructions / ctx._bg_wait_injections; 永不抛, 返回是否注入。
    条件 (全部满足才注入):
      - 非子代理 (子代理自身无后台委派收口语义)
      - final_answer 为空 (尚未收尾)
      - tool_results 里存在 task(background=True) 调用
      - wait_agent 调用次数 < 后台 task 次数 (还有没收的后台子代理)
      - 注入次数 < _BG_WAIT_MAX_INJECTIONS (有界, 超限交还 idle_round_limit)
    注入文案: 逼 LLM 停手, 调 wait_agent 等后台子代理返回, 再用 list_agents/read_file 接产物,
    不要自己重复它正在做的探查。
    """
    try:
        if getattr(ctx, "_is_subagent", False):
            return False
        if (getattr(ctx, "final_answer", "") or "").strip():
            return False
        tool_results = getattr(ctx, "tool_results", None) or []
        bg_task_count = 0
        wait_agent_count = 0
        for r in tool_results:
            tc = (r or {}).get("tool_call", {}) or {}
            name = tc.get("name", "")
            if name == "task" and bool((tc.get("arguments") or {}).get("background")):
                bg_task_count += 1
            elif name == "wait_agent":
                wait_agent_count += 1
        if bg_task_count == 0:
            return False
        if wait_agent_count >= bg_task_count:
            return False  # 已有对应次数的 wait_agent, 收口正常, 不逼
        inj = int(getattr(ctx, "_bg_wait_injections", 0) or 0)
        if inj >= _BG_WAIT_MAX_INJECTIONS:
            return False
        ctx._bg_wait_injections = inj + 1
        ctx.forced_instructions = (
            f"⚠️ 你已派 {bg_task_count} 个后台子代理但还没收结果 (wait_agent 仅 {wait_agent_count} 次)：\n"
            "立即停手, 调 wait_agent(timeout_min=60, timeout_max=600) 等后台子代理返回。"
            "命中后 list_agents(include_completed=True) 查 state, 子代理写好的产物用 read_file 接住/确认。"
            "不要再自己 read_file/execute_shell 重复它已覆盖的探查 — 你重复探查就是在浪费轮次, "
            "还会撞循环守卫被杀。汇总子代理结果给用户 + 补缺口后即可 update_goal(complete)"
            "（对等连接走 query_peers / followup_task, 不代转述）。"
        )
        logger.warning(
            f"后台委派收口: 主代理已派 {bg_task_count} 个后台 task, wait_agent 仅 {wait_agent_count} 次 → "
            f"注入强制 wait 指令 (第 {inj + 1}/{_BG_WAIT_MAX_INJECTIONS} 次)"
        )
        return True
    except Exception:
        return False


def _force_finish_if_explore_no_write(ctx) -> bool:
    """刀6: 探查型无产出强制收尾 — 命中则注入 forced_instructions 并返回 True。

    纯函数副作用只改 ctx.forced_instructions / ctx._explore_force_injections;
    异常吞掉返回 False, 不影响主循环。
    条件 (全部满足才注入):
      - 非子代理 (子代理有 idle-timeout 等自己的出口机制, 探索型子代理
        本来就该多探查, 不得被逼交产出)
      - final_answer 为空 (0 实质文字产出)
      - 探查类工具 (execute_shell/search_files/read_file) 累计 ≥8 次
      - 0 次 write_file/edit_file 成功, task_progress 也无 file_written capability
      - 连续多轮无实质进展 (react_depth - _last_real_progress_round ≥2)
      - 注入次数 <2 (有界, 超限交还 idle_round_limit 兜底)
    [2026-12-14 永久关闭] 质量门清理：刀6 与 no_write 兜底 + stall 三重判"无 write 即停"，
    是"执行到一半就停"的错杀主因。对照 OpenCode 只靠 needsContinuation 终止；
    探查够不够由 LLM 自行判断，不再强制逼写。
    """
    return False


# 2026-10-22: "已声明完成 + 有实质答案文本 + 零交付物" 的收尾口径。
# 现场 (mini e2e 2026-10-21 12:57): 子代理读完 12 个文件 → update_goal(complete)
# → 下一轮 LLM 返回 3684 字完整报告 (无工具调用) → **同一轮** Stall guard 命中
# (_real_round_gap>=5) 直接 break 且 exit_reason=idle_round_limit (在
# _FAILURE_EXIT_REASONS 里) → spawn 判"子代理未返回有效结果" → 主代理拿不到交付物，
# 只能自己重写一遍。文本就是答案正文，只是没落盘 —— 判死等于把已完成的工作扔掉。
_DECLARED_ANSWER_NUDGE_MAX_CHARS = 12000


def _declared_answer_without_file(ctx) -> str:
    """返回"声称完成 + 有实质答案文本 + 零交付物"时的答案正文, 否则 ""。

    只在下列全部成立时给文本（任一不成立返回 ""，交给原 stall guard 逻辑）：
      - `update_goal(complete)` 已置 `_agent_declared_complete`
      - `final_answer` 还是空的
      - 没有任何成功的 write_file / edit_file，task_progress 也无 file_written
      - `_pending_reply` 是一段**实质**答案（≥150 字、非"接下来我…"中间态）
    纯函数（只读 ctx），异常吞掉返回 ""。供 stall guard 与守卫测试共用。
    """
    try:
        if (getattr(ctx, "final_answer", "") or "").strip():
            return ""
        for r in getattr(ctx, "tool_results", None) or []:
            if not (r or {}).get("success"):
                continue
            _name = ((r or {}).get("tool_call", {}) or {}).get("name", "")
            if _name in ("write_file", "edit_file"):
                return ""
        _tp = getattr(ctx, "task_progress", None)
        if _tp and any(
            getattr(c, "kind", "") == "file_written"
            for c in (getattr(_tp, "completed_capabilities", None) or [])
        ):
            return ""
        _txt = getattr(ctx, "_pending_reply", "") or ""
        if _txt.lstrip().startswith("{"):
            _x = _extract_text_from_json(_txt)
            _txt = _x if (_x and not _is_raw_json_chunk(_x)) else ""
        _txt = strip_thinking_blocks(_txt)
        # 2026-10-23: 只读分析型子代理不一定调用 update_goal(complete)。
        # 只要它已实际读过文件、正文又是实质分析，就按"正文即完成"处理；
        # 否则会继续空转到 Layer 1/Stall guard，把已完成的 3k+ 字报告扔掉。
        if not (
            getattr(ctx, "_agent_declared_complete", False)
            or _readonly_answer_ready(ctx, _txt)
        ):
            return ""
        if not _has_substantive_answer(_txt):
            return ""
        return _txt
    except Exception:
        return ""


def _declared_answer_write_nudge(text: str) -> str:
    """把"你已有答案正文，只是没落盘"变成一条可执行的 write_file 指令。

    把答案正文原样附在指令里（而不是只说"写你上一条回复"）—— 压缩/滑动窗口
    可能已经把上一条 assistant 消息裁掉，附正文才能保证这一枪一定能写出来。
    """
    _body = str(text or "")
    if len(_body) > _DECLARED_ANSWER_NUDGE_MAX_CHARS:
        _body = _body[:_DECLARED_ANSWER_NUDGE_MAX_CHARS] + "\n\n…（正文过长已截断）"
    return (
        "⚠️ 你已经声明完成，但**一个文件都没有写**。任务要求的是文件交付物，"
        "口头结论不算完成。\n"
        "现在**立刻**调用 write_file：路径用任务里指定的那个（没指定就用当前目录下一个"
        "语义化文件名，报告类用 .md）。内容就用下面这段你上一条回复的正文，"
        "原样写入、不要重新分析、不要再 read_file / search_files。\n"
        "写完再调用 update_goal(action='complete')。\n\n"
        "----- 待写入的正文（原样）-----\n"
        f"{_body}\n"
        "----- 正文结束 -----"
    )


def _declared_answer_stall_action(ctx) -> tuple[str, str]:
    """Stall guard 命中时对"已声明完成 + 有正文 + 零交付物"的两段式处理。

    返回 (action, text):
      ("nudge", 正文)  → 第一次：注入强制 write_file 指令，本轮继续（不 break）
      ("accept", 正文) → 第二次仍未落盘：收下正文当答案（completed_with_answer）
      ("", "")         → 不适用，走原 stall guard 逻辑

    有界：`_declared_write_nudge_used` 保证强推只注入一次，不会每轮刷屏。
    """
    _txt = _declared_answer_without_file(ctx)
    if _txt:
        # 强推时把正文**存一份**：下一轮 LLM 多半回的是 tool_calls（content 空）
        # 或"我现在去写文件"的中间态，届时现算 _pending_reply 会得空，导致
        # accept 分支失效又退回 idle_round_limit 判死（mini3 实测 13:35:01）。
        ctx._declared_answer_cached = _txt
    _cached = getattr(ctx, "_declared_answer_cached", "") or ""
    if _agent_cannot_write(ctx):
        # 只读 agent (explore/analyze/orchestrator) 根本调不了 write_file：
        # 注入"立刻 write_file"是空指令，mini6 就是这样白烧 900s 硬超时。
        # 直接收下正文（spawn 负责代笔下盘）。
        _ro = _txt or _cached
        if _ro:
            logger.warning(
                f"Stall guard: 该 agent 类型禁用 write_file → 不注入写盘指令, "
                f"直接收下 {len(_ro)} 字正文 (落盘由 spawn 代笔)"
            )
            return "accept", _ro
        return "", ""
    if not getattr(ctx, "_declared_write_nudge_used", False):
        if not _txt:
            return "", ""
        ctx._declared_write_nudge_used = True
        return "nudge", _txt
    _fallback = _txt or _cached
    if not _fallback:
        return "", ""
    return "accept", _fallback


# 2026-10-23: 只对“代码/项目分析”类主任务要求抽查子代理结论。
# 旧版把“调研/总结/报告”也算进来，会误伤“派子代理抓数据 → 主代理汇总成
# research_report.md”的正常数据采集任务（test_e2e_multiagent_complex_task）。
_SUBAGENT_VERIFY_ACTION_RE = re.compile(
    r"分析|对比|比较|审计|评估|审查|梳理|" r"analy|compare|review|audit",
    re.IGNORECASE,
)
_SUBAGENT_VERIFY_TARGET_RE = re.compile(
    r"代码|源码|仓库|项目|文件|模块|架构|测试|实现|函数|接口|依赖|"
    r"code|repo|project|module|test|architect|implementation|"
    r"\.(?:py|js|mjs|ts|tsx|go|rs|java|cpp|c|h)\b",
    re.IGNORECASE,
)


def _tool_result_text(result: Dict[str, Any]) -> str:
    raw = (result or {}).get("result")
    if isinstance(raw, dict):
        for k in ("answer", "output", "content", "result", "text"):
            if raw.get(k):
                return str(raw.get(k))
        return str(raw)
    return str(raw or "")


def _subagent_result_positions(ctx) -> List[int]:
    """返回 tool_results 里“有实质结论”的 task/orchestrate 结果下标。"""
    positions: List[int] = []
    for i, r in enumerate(getattr(ctx, "tool_results", None) or []):
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("task", "orchestrate"):
            continue
        if len(_tool_result_text(r).strip()) >= 200:
            positions.append(i)
    return positions


def _verification_action_key(result: Dict[str, Any]) -> str:
    """主代理“独立抽查”动作的去重键（read 路径 / 执行命令）。"""
    tc = (result or {}).get("tool_call") or {}
    name = tc.get("name", "")
    if name not in ("read_file", "execute_shell", "execute_python"):
        return ""
    args = tc.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    if not isinstance(args, dict):
        args = {}
    if name == "read_file":
        p = args.get("path") or args.get("filepath") or ""
        return f"read:{os.path.abspath(os.path.expanduser(str(p)))}" if p else ""
    cmd = args.get("command") or args.get("code") or ""
    return f"run:{str(cmd).strip()[:500]}" if cmd else ""


def _subagent_verification_status(ctx) -> tuple[bool, str, int, int]:
    """主代理汇总子代理结论前，是否缺少独立事实抽查。

    Returns (needed, detail, actions_done, actions_needed).
    只对“代码/项目分析”类主任务生效（分析/对比/审计 + 代码/项目/文件等目标）；
    纯数据采集/调研（如“抓热搜再汇总”）不触发，只读子代理自身也不触发。
    """
    try:
        if getattr(ctx, "_is_subagent", False):
            return False, "", 0, 0
        task = str(getattr(ctx, "task_description", "") or "")
        if not (
            _SUBAGENT_VERIFY_ACTION_RE.search(task)
            and _SUBAGENT_VERIFY_TARGET_RE.search(task)
        ):
            return False, "", 0, 0
        positions = _subagent_result_positions(ctx)
        if not positions:
            return False, "", 0, 0
        last = positions[-1]
        keys = set()
        for r in (getattr(ctx, "tool_results", None) or [])[last + 1 :]:
            if not (r or {}).get("success"):
                continue
            k = _verification_action_key(r)
            if k:
                keys.add(k)
        needed = 2 if len(positions) >= 2 else 1
        if len(keys) >= needed:
            return False, "", len(keys), needed
        detail = (
            f"你已汇总 {len(positions)} 个子代理的结论，但之后只做了 "
            f"{len(keys)} 次独立事实抽查（至少需要 {needed} 次）。"
            "请先 read_file 子代理引用的源码/文件，或执行测试/命令核实关键结论，"
            "再输出最终报告；不要把子代理的未验证结论直接当事实。"
        )
        return True, detail, len(keys), needed
    except Exception:
        return False, "", 0, 0


def _completion_contract_gate(ctx) -> tuple[bool, str]:
    """把任务明说的“必需文件 + 测试命令”纳入完成门。"""
    try:
        if getattr(ctx, "_is_subagent", False):
            return False, ""
        # 2026-11-27 规划模式白名单: 契约物检查 (必需文件/测试命令) 对规划模式不适用,
        # 完成门改由 plan_mode_completion_gate 接管 (只查写入计划 + 建 todo)。
        if getattr(ctx, "plan_only_mode", False):
            return False, ""
        if _agent_cannot_write(ctx):
            return False, ""
        # 2026-10-29: 必需文件只看节点自己的任务（_goal_anchor 剥过的原任务），
        # 组合体里夹带的上游回答/脚本模板变量路径不算本节点要求（⑦⑩⑧ 假失败）。
        verdict = evaluate_completion_contract(
            str(getattr(ctx, "task_description", "") or ""),
            getattr(ctx, "tool_results", None),
            can_write=True,
            node_task=_classification_task(ctx),
        )
        if verdict.get("ok"):
            return False, ""
        detail = str(verdict.get("detail") or "任务契约未满足")
        nudges = int(getattr(ctx, "_completion_contract_nudges", 0) or 0)
        if nudges < 3:
            ctx._completion_contract_nudges = nudges + 1
            # 2026-11-09 (cdd6e9ae): 只催"补缺的", 不许把已完成的探查/验证从头重做。
            try:
                from core.multi_agent_v2.agents.verify_claim import (
                    ONLY_MISSING_PARTS_HINT as _only_missing,
                )
            except Exception:  # noqa: BLE001
                _only_missing = ""
            ctx.forced_instructions = (
                "⚠️ 完成契约未满足，不能声明完成：\n"
                f"{detail}\n"
                "请先补齐上述文件/测试，再调用 update_goal(action='complete')。"
                "不要用总结文字代替实际产物。"
                f"{_only_missing}"
            )
            ctx.final_answer = ""
            ctx._agent_declared_complete = False
            logger.warning(f"完成契约拦截: {detail[:200]}")
            return True, "completion_contract_unmet"
        ctx.last_error = detail
        ctx.exit_reason = "completion_contract_unmet"
        ctx._verification_blocked = True
        if getattr(ctx, "_verification_blocked_retries", 0) < 1:
            # 2026-11-11: 契约三次未满足 → 同款「继续修/收手」弹窗 (core 零 UI, CLI 消费);
            # 续接通道只给 1 次, 防死循环 (retries>=1 走原失败路径)
            ctx.clarification_options = [
                {
                    "label": "继续补齐契约",
                    "description": f"任务契约未满足: {detail[:120]}，再给一轮机会",
                    "action": "accepted",
                },
                {
                    "label": "就此收手",
                    "description": "保留改动，任务标记为未完成",
                    "action": "rejected",
                },
            ]
            # 2026-12-20 oil-pipe 会话: 弹窗不带进度, 用户无法判断「哪些做完了 /
            # 哪些没做 / 下一步干嘛」(用户原话「我哪知道他完成到哪了」)。挂进度
            # 核对数据块 (core 零 UI, CLI 渲染 ✅已完成/❌未完成/▶下一步)。
            ctx.clarification_progress = contract_progress_block(
                verdict, getattr(ctx, "tool_results", None)
            )
            ctx.clarification_question = "任务契约三次未满足，是否继续？"
            ctx.interrupted = False
            logger.warning(
                f"完成契约耗尽纠正次数 → 挂「继续修/收手」弹窗: {detail[:200]}"
            )
        else:
            ctx.interrupted = True
            logger.warning(f"完成契约耗尽纠正次数，如实失败: {detail[:200]}")
        return False, "completion_contract_unmet"
    except Exception as _e:
        logger.debug(f"完成契约门跳过: {_e}")
        return False, ""


def _is_group_wake_task(ctx) -> bool:
    """P2⑦ (2026-11-02): 任务来自 BOT 大圈群聊唤醒拼接体（纯标记判定）。

    WAKE_TASK_MARK 在 raw task_description 或 _goal_anchor（子代理原任务）
    任一处 → 群唤醒。脚手架词（落盘/文件/交付）不参与判定。
    """
    raw = str(getattr(ctx, "task_description", "") or "")
    anchor = str(getattr(ctx, "_goal_anchor", "") or "").strip()
    try:
        from core.group.delivery import WAKE_TASK_MARK as _mark
    except Exception:  # noqa: BLE001
        _mark = _WAKE_TASK_MARK_FALLBACK
    return _mark in raw or (bool(anchor) and _mark in anchor)


def _p03_production_flag(ctx) -> bool:
    """P0-3 零交付物门产出型标记：关键词命中 且 非群聊唤醒。

    P2⑦ (2026-11-02 用户拍板缺陷B)：群唤醒脚手架的硬约束块已声明
    「不要写文件落盘 —— 你的回复正文就是交付物（系统直接放行）」，
    讨论正文里的「改/修改」等词不该触发 P0-3 逼续轮（2026-11-01/02
    现场：relay 任务「还有哪里可以再改」被 P0-3 拦，好回复扣
    「⚠️ 未完成」前缀）。豁免只认唤醒标记（_is_group_wake_task），
    不重解析正文措辞；普通任务语义不变。

    关键词判定行保留 `_is_production = any(kw in _task for kw in
    _PRODUCTION_KEYWORDS)` 源码形态 —— test_regress_stall_gate_analyze
    接线守卫按该字面源扫描，防任何位点回潮内联词表。
    """
    _task = _classification_task(ctx)
    _is_production = any(kw in _task for kw in _PRODUCTION_KEYWORDS)
    # 2026-11-11: 词表命中后追加否定语境过滤 —— 全部出现点都被「不要/别/勿…」
    # 否定时撤掉产出型判定 (接线守卫按上面那行的字面源扫描, 本行是精化不是内联词表)。
    if _is_production:
        _is_production = _production_hits_unnegated(_task)
    return _is_production and not _is_group_wake_task(ctx)


def _goal_round_active(ctx) -> bool:
    """轮次到顶时 goal-round 续轮是否仍"活着"（2026-11-18 方案 A）。

    判定与 goal-round 续轮注入门（L7482/7508）同源：产出型任务、尚无交付物、
    当前文本回复也不算可接受答案 → 目标还没达成，值得再给有限轮次。

    红线（防无限续轮）：上限封顶在 `max_iterations + _GOAL_ROUND_MAX_EXTENSION`；
    到顶后无论交付物有没有都返回 False，让 round_limit 正常收尾。被中断或已有
    final_answer  likewise 立即 False。任何异常 → False（保守，不制造续轮）。
    """
    if ctx is None:
        return False
    try:
        if getattr(ctx, "interrupted", False) or getattr(ctx, "final_answer", None):
            return False
        _base = int(getattr(ctx, "max_iterations", 0) or 0)
        _depth = int(getattr(ctx, "react_depth", 0) or 0)
        if _base <= 0 or _depth >= _base + _GOAL_ROUND_MAX_EXTENSION:
            # 2026-11-25 P1: goal-round 续轮耗尽必须可见（旧行为静默停）
            if _depth >= _base + _GOAL_ROUND_MAX_EXTENSION:
                logger.info(
                    f"goal-round 续轮耗尽: depth={_depth} 已达上限 "
                    f"max_iterations={_base}+{_GOAL_ROUND_MAX_EXTENSION}="
                    f"{_base + _GOAL_ROUND_MAX_EXTENSION}，停止续轮"
                )
            return False
        if not _p03_production_flag(ctx):
            return False
        if getattr(ctx, "_deliverable_verified", False) or _has_real_deliverable(ctx):
            return False
        if _text_answer_acceptable(ctx, getattr(ctx, "_pending_reply", "") or ""):
            return False
        return True
    except Exception:
        return False


def _is_group_chat_caliber(ctx) -> bool:
    """P2⑥ (2026-11-01): 任务是否「群聊对话口径」—— unbacked-claim 门的豁免信号。

    复用唤醒门两处既有单一来源判定，**不在 gate 里重解析文本**：
    ① 任务来自 BOT 大圈唤醒拼接体（WAKE_TASK_MARK，惰性 import delivery.py，
       取不到回落字面量 —— 与 _wake_user_task 同源，漂移由
       test_regress_group_wake_text_answer_gate 两端锁死）；
    ② 剥壳后的群消息正文**非产出型 / 无文件交付物要求**（零交付门同源：
       _is_production_task_sync，脚手架词不许冒充任务要求）。
    两者齐 → 答复里的「已验证」多半是「我核过推理」，不是跑验证器，
    催验证器输出是误伤。产出型任务（含群唤醒但正文要产物）不豁免。
    """
    return _is_group_wake_task(ctx) and not _is_production_task_sync(ctx)


# P1-C (2026-11-21): 弹窗/收尾注文案按 kind 分 — 三种门结果不再共用一句「验证未通过」。
# 单一来源：弹窗 option description、clarification_question、⚠️ 收尾注全走这里。
# 注意：表格只管**文案**，不断言催改次数/弹窗资格（软硬档行为归 verify_claim，
# P0-A 把 unbacked hard→soft 时本表不受影响 —— 三种 kind 的归因句照旧齐全）。
_VERIFICATION_BLOCKED_LINES = {
    "verification_failed": "验证器最后一次运行是红的，且失败后没有再改文件",
    "verification_stale": "验证器红了之后又改了文件，但还没重跑验证器",
    "verification_claim_unbacked": "收尾声称「验证/测试通过」，但工具流水里没有改动之后的通过记录",
}
_VERIFICATION_BLOCKED_FALLBACK_LINE = "验证未通过"


def _verification_blocked_line(reason: str) -> str:
    """按 kind 的归因一行句（弹窗 + ⚠️ 收尾注单一来源, P1-C 2026-11-21）。

    三种门结果（failed / stale / unbacked）各出准确文案；其它 kind
    （selftest / html / unknown 兜底）落回通用句，不编造专属文案。
    """
    return _VERIFICATION_BLOCKED_LINES.get(
        str(reason or ""), _VERIFICATION_BLOCKED_FALLBACK_LINE
    )


# 2026-12-06 P0: continuation popup 结构化 FACTS — description 增加：
# ① spec_reconcile 结构化 FAIL 列表（category/token/source/found），
# ② agent 上一轮动作摘要，
# ③ 「继续修复」会做什么。
def _spec_fail_detail(ctx) -> List[Dict[str, Any]]:
    """spec_reconcile 结构化 FAIL 列表：未落地 spec token 的 {category, token, source, found}。"""
    snap = getattr(ctx, "spec_snapshot", None)
    if not snap:
        return []
    try:
        from core.multi_agent_v2.agents.spec_evidence import build_spec_evidence, spec_reconcile
        # 2026-12-07: repo_root=os.getcwd() + 证据面对账 (SpecEvidence)
        _evidence = build_spec_evidence(ctx, os.getcwd())
        _rep = spec_reconcile(snap, str(_deliverable_text(ctx) or ""), repo_root=os.getcwd(), evidence=_evidence)
        return [e for e in (_rep.get("classified") or []) if e.get("found") is False]
    except Exception:
        return []


def _agent_last_action_summary(ctx) -> Optional[str]:
    """上一轮工具动作摘要：工具名 + 关键参数（截断）+ 成败。"""
    results = getattr(ctx, "tool_results", None) or []
    if not results:
        return None
    last = results[-1]
    tc = last.get("tool_call") or {}
    name = tc.get("name") or last.get("tool") or ""
    args = tc.get("arguments") or {}
    if isinstance(args, str):
        args_txt = args[:80]
    else:
        args_txt = ", ".join(f"{k}={v}" for k, v in list(args.items())[:3])[:80]
    status = "成功" if last.get("success") else "失败"
    return f"{name}({args_txt}) [{status}]" if name else None


def _continue_fix_description(reason: str, fail_detail: List[Dict[str, Any]]) -> str:
    """「继续修复」将做什么：针对缺项的下一步。"""
    if not fail_detail:
        return "按验证器证据，在现有交付物上补缺项并重跑验证器，全部落地后再声明完成。"
    names = "、".join(e.get("token", "") for e in fail_detail[:6])
    cats = {}
    for e in fail_detail:
        c = e.get("category", "")
        cats[c] = cats.get(c, 0) + 1
    cat_desc = "，".join(f"{k}{v}" for k, v in cats.items())
    return f"针对缺项 {names}（{cat_desc}）：重写/补齐对应交付物内容，再重跑验证器与规格对账，全部落地后声明完成。"


def _attach_verification_blocked(ctx, reason: str, message: str) -> None:
    """预算用尽的单一落点: 压回归因 + (主代理且未用过续接) 挂「继续修/收手」弹窗数据。

    2026-11-11: 门内耗尽分支与收尾兜底走同一份实现，不许各写一套。
    架构红线: **core 零 UI** —— 只把数据挂 ctx（ClarificationMiddleware 同款
    `clarification_options` / `clarification_question`），CLI 侧 select_option 消费。
      - 主代理首次用尽 → `interrupted=False`，等用户拍板；
      - 子代理（后台跑、无交互上下文）/ 续接通道已用过 → 原「如实失败」路径。
    P1-C (2026-11-21): 弹窗 description / 问句 / ⚠️ 收尾注按 kind 出文案
    （`_verification_blocked_line` 单一来源），三种门结果不再共用一句「验证未通过」。
    """
    ctx.last_error = str(message or "")[:400]
    ctx.exit_reason = reason
    ctx._verification_blocked = True
    _popup_ok = (
        not getattr(ctx, "_is_subagent", False)
        and getattr(ctx, "_verification_blocked_retries", 0) < 1
    )
    # P1-C: 按 kind 的归因一行句 (弹窗 + 收尾注共用, 单一来源 _verification_blocked_line)
    _line = _verification_blocked_line(reason)
    _msg = str(message or "")[:120]
    # P0: continuation popup 结构化 FACTS — description 增加 spec FAIL 列表 + 上一轮动作 + 继续修要做什么
    _fail_detail = _spec_fail_detail(ctx)
    _last_action = _agent_last_action_summary(ctx)
    _continue_what = _continue_fix_description(reason, _fail_detail)
    _continue_desc = (
        f"{_line}: {_msg}，再给一轮机会" if _msg else f"{_line}，再给一轮机会"
    )
    _facts_parts = [_continue_what]
    if _fail_detail:
        _facts_parts.append(
            "【规格缺项】" + "; ".join(f"{e['token']}({e['category']})" for e in _fail_detail[:6])
        )
    if _last_action:
        _facts_parts.append(f"【上一轮动作】{_last_action}")
    _continue_desc = f"{_continue_desc}\n\n" + "\n".join(_facts_parts)
    if _popup_ok:
        ctx.clarification_options = [
            {
                "label": "继续修复验证",
                "description": _continue_desc,
                "action": "accepted",
            },
            {
                "label": "就此收手",
                "description": "保留改动，任务标记为未完成",
                "action": "rejected",
            },
        ]
        # P1: 有可用检查点时追加「回滚续做」选项，供用户选择回滚到断点后续跑
        # 回滚确认本身不得阻断主流程，异常吞掉、只保留基础两项选项
        try:
            from core.memory.rollback_confirm import maybe_mount_rollback_confirm
            if maybe_mount_rollback_confirm(ctx, reason):
                _rc = getattr(ctx, "rollback_confirm", None)
                if _rc:
                    ctx.clarification_options.append({
                        "label": "回滚续做",
                        "description": (
                            f"回滚到检查点 {_rc.checkpoint_id[:12]}，重跑「{_rc.checkpoint_summary}」，"
                            f"涉及文件：{', '.join(_rc.files_to_rollback)}"
                        ),
                        "action": "rollback",
                    })
        except Exception:  # noqa: BLE001 — 回滚弹窗旁路，绝不阻断验证门主流程
            logger.debug("maybe_mount_rollback_confirm 异常，已吞掉", exc_info=True)
        ctx.clarification_question = f"{_line}，是否继续？"
        ctx.interrupted = False
        # 2026-11-11 真机实测 (xl-scn-a): 循环被 plan_check 强杀 → 收尾先追加
        # 「中途强制终止」提示, 随后收尾兜底才把归因压回 verification_failed 并挂弹窗。
        # 用户此刻被问"继续修/收手", 再看到"已被强制终止, 用 -c 续接"是自相矛盾的
        # 错误指路 (且弹窗就提供续跑)。弹窗态把这条提示剔掉, 只留验证证据不足说明。
        _ans = str(ctx.final_answer or "")
        if _MIDDLEWARE_KILL_HINT in _ans:
            ctx.final_answer = _ans.replace(_MIDDLEWARE_KILL_HINT, "")
        _note = (
            f"\n\n⚠️ {_line}，系统不把它标记为成功，" "需用户拍板（继续修 / 收手）。"
        )
        logger.warning(f"验证证据门: {reason} → 挂「继续修/收手」弹窗 (预算用尽)")
    else:
        ctx.interrupted = True
        # 2026-11-13 (用户现场「点继续后没反应」): 续接通道已用过 (retries>=1),
        # 这是**最后一次**机会。旧尾注只说"不标记成功", 没告诉用户"续接已用尽,
        # 不会再有第二次弹窗了" → 用户点了继续、问题没修好、第二次 run 静默失败,
        # 屏幕上没有明确反馈, 感知就是"没反应"。这里点明: 续接机会已用完。
        _retries_used = int(getattr(ctx, "_verification_blocked_retries", 0) or 0)
        _note = f"\n\n⚠️ {_line}，系统不把这次运行标记为成功。" + (
            f"你已用过 { _retries_used } 次「继续修复」续接机会，"
            "这是最后一次，不会再有第二次弹窗了 —— 需要继续请人工修复验证器"
            "或重开任务。"
            if _retries_used >= 1
            else ""
        )
        logger.warning(
            f"验证证据门: {reason} → 如实失败（连续纠正已用尽, retries={_retries_used}）"
        )
    # 提示只追加一次 (门内耗尽 + 收尾兜底/多次调用都可能走到这里)
    if _note.strip() not in str(ctx.final_answer or ""):
        ctx.final_answer = ((ctx.final_answer or "").rstrip() + _note).strip()


_VERIFICATION_HARD_KINDS = {
    "failed": "verification_failed",
    "unbacked_claim": "verification_claim_unbacked",
    # 类 4 (2026-11-02): 交付物自带 __main__ 自测
    "selftest_not_run": "verification_selftest_failed",
    "selftest_failed": "verification_selftest_failed",
    "selftest_stale": "verification_selftest_failed",
    # 类 6 (2026-11-06): 可运行 HTML 交付物
    "html_element_mismatch": "verification_html_not_runnable",
    "html_entry_mismatch": "verification_html_not_runnable",
    # T2 (2026-11-30): 不变量自检违例 — 交付网格违背 agent 自己声明的谓词,
    # 收尾兜底同样压回如实失败 (invariant_violation ∈ orchestrator 回炉链)。
    "invariant_violated": "invariant_violation",
}


def _finalize_verification_issue(ctx) -> None:
    """收尾前最后一道验证门: 预算已用尽且问题仍硬 → 压回归因 + 挂弹窗数据。

    2026-11-09 引入（现场 demo4: 门 nudge 时清空 final_answer → 下一轮"只给
    文本不声明完成" → 耗尽分支永远走不到 → 定稿链把正文收回来 → 假完成）。
    2026-11-11: 抽成单一来源，并在**软收尾提升之前**调用 —— 否则
    `idle_round_limit` 会先被提升成 `completed_with_answer` 并烧一次质检 LLM
    （红验证器场景质检必须零调用），归因也被洗白。软类/豁免类/预算未耗尽一律
    不动归因 (2026-11-21 P0-A 收口: soft 档在此打 `_verification_unverified_claim`
    标记放行, 不挂弹窗 —— 旧行为是 soft 预算耗尽仍挂弹窗, 实测误伤)。
    """
    try:
        # 2026-11-27 规划模式白名单: 验证器证据语义不适用于规划模式 (无交付物验证),
        # 收尾由 plan_mode_completion_gate 的放行标记 (_plan_mode_incomplete) 接管。
        if getattr(ctx, "plan_only_mode", False):
            return
        if not ctx.final_answer or getattr(ctx, "_data_ref_blocked", False):
            return
        from core.multi_agent_v2.agents.verify_claim import (
            consume_verification_nudge,
            invariant_issue,
            verification_issue,
        )

        _issue = verification_issue(ctx, str(ctx.final_answer or ""))
        if not _issue:
            # T2 (2026-11-30): 验证器证据无异常 → 再看不变量自检 (与完成门同序)
            _issue = invariant_issue(ctx)
        if not _issue:
            return
        _kind = str(_issue.get("kind") or "")
        # P0-A 收口 (2026-11-21, react_core 两行之二): severity=soft → 打
        # `_verification_unverified_claim` 标记后放行 — 不挂弹窗、不改写 exit_reason
        # (与循环内门的 soft 放行同口径; stale_failure 无 severity 键, 行为不变)。
        if str(_issue.get("severity") or "") == "soft":
            ctx._verification_unverified_claim = True
            logger.info(f"验证证据门收尾兜底: {_kind} 软档放行 (标记照打, 不挂弹窗)")
            return
        _v_reason = _VERIFICATION_HARD_KINDS.get(_kind)
        if not _v_reason:
            return
        if consume_verification_nudge(ctx, _issue) is not None:
            return  # 预算没耗尽 → 留给主循环继续催改, 收尾不越权
        _attach_verification_blocked(ctx, _v_reason, str(_issue.get("message") or ""))
        logger.warning(
            f"验证证据门收尾兜底: {_v_reason} → 压回如实失败"
            " (nudge 预算已用尽, 问题仍硬)"
        )
    except Exception as _ve_e:
        logger.debug(f"验证证据门收尾兜底跳过: {_ve_e}")


def _finalize_contract_issue(ctx, _cv_detail: str, _cv_verdict: Dict[str, Any] | None = None) -> None:
    """收尾前契约门兜底 (2026-11-12 P1-A): 契约未满足且走别的出口时, 补挂弹窗。

    与 `_finalize_verification_issue` 同位（`_promote_soft_stop` 之前调用）:
    主循环里的 `_completion_contract_gate` 在「3 次催改用尽」时挂弹窗, 但收尾咽喉
    的契约检查是**独立的再算一次** —— 若循环因轮次耗尽 / 早退出没走到门内耗尽
    分支, 这里补挂同款「继续补齐契约 / 就此收手」弹窗数据 (retries<1 且非子代理),
    归因压回 completion_contract_unmet 不被洗白。

    防死循环仍走 `_verification_blocked_retries` (ContextVar 跨 run 继承):
    续接已用过 (retries>=1) → 不挂弹窗, 子代理照旧不弹。

    红线: 契约已满足 (ok=True) / 主代理首次用尽 → 不动; 子代理 → 不挂弹窗。
    """
    try:
        # 2026-11-27 规划模式白名单: 契约物收尾兜底不适用 (规划模式无必需文件/测试命令),
        # 收尾由 plan_mode_completion_gate 接管。
        if getattr(ctx, "plan_only_mode", False):
            return
        if not getattr(ctx, "final_answer", None):
            return
        # 契约已满足 → 不越权 (调用方已判 ok=False 才进来, 这里是双保险)
        if getattr(ctx, "_is_subagent", False):
            return
        if getattr(ctx, "_verification_blocked_retries", 0) >= 1:
            return  # 续接通道已用过 → 不挂弹窗, 走原失败路径
        if getattr(ctx, "_verification_blocked", False):
            return  # 验证门已挂弹窗 (归因 verification_*) → 不重复挂契约弹窗
        # 归因 + 弹窗数据 (与 _attach_verification_blocked 同款, 契约文案)
        ctx.last_error = _cv_detail
        ctx.exit_reason = "completion_contract_unmet"
        ctx._verification_blocked = True
        ctx.clarification_options = [
            {
                "label": "继续补齐契约",
                "description": f"任务契约未满足: {_cv_detail[:120]}，再给一轮机会",
                "action": "accepted",
            },
            {
                "label": "就此收手",
                "description": "保留改动，任务标记为未完成",
                "action": "rejected",
            },
        ]
        # 2026-12-20 oil-pipe 会话: 收尾兜底弹窗同样挂进度核对块 (缺项 + 已写
        # 文件 + 下一步)。_cv_verdict 为 None (旧调用点) 时缺项只能落到
        # detail 单行, 数据块其余面照旧可用。
        if _cv_verdict is not None:
            ctx.clarification_progress = contract_progress_block(
                _cv_verdict, getattr(ctx, "tool_results", None)
            )
        else:
            _pb = contract_progress_block({}, getattr(ctx, "tool_results", None))
            _pb["open_items"] = [_cv_detail[:200]]
            _pb["next_step"] = "补齐上述缺项 → 重跑验证器 → 贴出通过输出再收尾"
            ctx.clarification_progress = _pb
        ctx.clarification_question = "任务契约未满足（收尾兜底），是否继续？"
        ctx.interrupted = False
        # 同 _attach_verification_blocked: 弹窗态剔除「中途强制终止」误导提示
        _ans = str(ctx.final_answer or "")
        if _MIDDLEWARE_KILL_HINT in _ans:
            ctx.final_answer = _ans.replace(_MIDDLEWARE_KILL_HINT, "")
        logger.warning(
            f"完成契约收尾兜底: completion_contract_unmet → 挂「继续补齐契约/收手」弹窗"
            f" (预算用尽, {_cv_detail[:120]})"
        )
    except Exception as _fc_e:
        logger.debug(f"完成契约收尾兜底跳过: {_fc_e}")


def _verification_evidence_gate(ctx: RunContext) -> tuple[bool, str]:
    """验证器证据门 (2026-10-24 基准实跑) — 验证器没通过就不许报成功。

    现场: 模型改完代码跑 `verify.sh`，输出 `python3: can't open file '/app/…'`
    （脚本里 APP_DIR 默认 /app），随后 `update_goal(complete)`、答复写
    "验证通过"。旧门只问"交付物读过/跑过吗"，跑过 `python3 pipeline.py`
    就算验证过 → 验证器失败这件事没人消费。复跑真实验证器是 9/10。

    三类问题（判定单源在 verify_claim.verification_issue）:
      failed         — 最后一次验证器失败且事后没改文件 → 连拦 3 次后挂「继续修/收手」弹窗
      stale_failure  — 验证器失败后又改了文件 → 只催一次重跑
      unbacked_claim — 声称"验证/测试通过"但无改动后的通过记录 → 同样有界
    预算用尽 (2026-11-11): 主代理侧不再静默判死 — 挂 clarification_options 弹窗数据
    (core 零 UI, CLI 消费), 用户选「继续」带修复指令续跑 1 次, 选「收手」如实失败。

    只在本轮"准备收尾"（有 final_answer / 已声明完成）时触发，中间轮不打扰。
    """
    print(f"\n{'#'*70}")
    print(f"[DEBUG-VERIFY-GATE] 验证证据门检查 | _agent_declared_complete={getattr(ctx, '_agent_declared_complete', False)} | final_answer={'有' if getattr(ctx, 'final_answer', None) else '无'}")
    print(f"{'#'*70}\n")
    # 2026-11-27 规划模式白名单: 规划模式不触发验证器证据检查, 改走
    # plan_mode_completion_gate (只查写入计划 + 建 todo, 不判验证器/契约物)。
    if getattr(ctx, "plan_only_mode", False):
        from core.multi_agent_v2.agents.plan_mode_gate import plan_mode_completion_gate

        return plan_mode_completion_gate(ctx)
    if not (
        getattr(ctx, "final_answer", None)
        or getattr(ctx, "_agent_declared_complete", False)
    ):
        return False, ""
    try:
        from core.multi_agent_v2.agents.verify_claim import (
            consume_verification_nudge,
            invariant_issue,
            verification_issue,
        )

        issue = verification_issue(ctx, "")
        if not issue:
            # T2 · P1-1 不变量自检门 (2026-11-30): 验证器证据无异常但交付网格
            # 违背 agent 自己声明的不变量 → 同款 issue 消费路径 (counter 独立,
            # 预算耗尽后 _attach_verification_blocked 把 exit_reason 压成
            # invariant_violation, 接 orchestrator 质检回炉链自修)。
            issue = invariant_issue(ctx)
        if not issue:
            return False, ""
        kind = str(issue.get("kind") or "")
        reason = {
            "failed": "verification_failed",
            "stale_failure": "verification_stale",
            "unbacked_claim": "verification_claim_unbacked",
            # 类 4 (2026-11-02): 交付物自带 __main__ 自测 —— 没跑/跑红/改后没重跑
            "selftest_not_run": "verification_selftest_failed",
            "selftest_failed": "verification_selftest_failed",
            "selftest_stale": "verification_selftest_failed",
            # 类 6 (2026-11-06): 可运行 HTML 交付物 —— 引用/入口/元素对不上
            "html_ref_missing": "verification_html_not_runnable",
            "html_element_mismatch": "verification_html_not_runnable",
            "html_entry_mismatch": "verification_html_not_runnable",
            # T2 (2026-11-30): 不变量自检违例 (反例坐标在 message 里)
            "invariant_violated": "invariant_violation",
        }.get(kind, "verification_unbacked")

        # P2⑥ 群聊对话口径豁免 (2026-11-01): 群聊口径里「已验证」多指「我核过
        # 推理」，不是跑验证器 —— 催验证器输出是误伤。判定复用唤醒门单一来源
        # （_is_group_chat_caliber: WAKE_TASK_MARK + 零交付门同源产出型判定），
        # 不在此处重解析文本。failed / stale_failure（验证器**真**失败）不豁免，
        # 产出型任务（含群唤醒但正文要产物）照旧硬门；标记照打留痕。
        if kind == "unbacked_claim" and _is_group_chat_caliber(ctx):
            ctx._verification_unverified_claim = True
            logger.info("验证证据门: 群聊对话口径「已验证」声称豁免（标记照打留痕）")
            return False, ""

        nudge = consume_verification_nudge(ctx, issue)
        if nudge:
            ctx.forced_instructions = nudge
            ctx.final_answer = ""
            ctx._agent_declared_complete = False
            logger.warning(f"验证证据门拦截({reason})：注入纠正指令")
            return True, reason

        if kind == "stale_failure" or issue.get("severity") == "soft":
            # 只提醒一次 —— 已经改过文件 / 声称只出现在交付物正文（可能是转述要求），
            # 给模型继续推进的空间，不判死；soft 情况留标记供事后诊断。
            if issue.get("severity") == "soft":
                ctx._verification_unverified_claim = True
                logger.warning(
                    "验证证据门: 交付物里的验证声称无输出支撑（已提示一次，放行但标记）"
                )
            return False, ""

        # 预算用尽 → 挂「继续修 / 收手」弹窗数据 (2026-11-11, 不再静默判死)
        # 架构红线: core 零 UI — 数据挂 ctx, CLI 侧消费; 子代理不挂弹窗。
        _attach_verification_blocked(ctx, reason, str(issue.get("message") or ""))
        return True, reason
    except Exception as _e:  # 门禁绝不能把主循环搞崩
        logger.debug(f"验证证据门跳过: {_e}")
        return False, ""


def _is_waiting_state(ctx: RunContext) -> bool:
    """2026-11-30: 运行上下文是否处于「等待用户确认」非终态。

    ClarificationMiddleware / 质检弹窗等已置：
      - ctx.interrupted = True
      - ctx.final_answer = "需要您的确认：…"（或 clarification_options 非空）
    此时不得被完成门/自检门拦截，也不得把 final_answer 清成 ""，
    否则 _is_waiting_handoff 将无法识别，循环会被误判为失败。
    """
    if not getattr(ctx, "interrupted", False):
        return False
    if getattr(ctx, "clarification_options", None):
        return True
    return str(getattr(ctx, "final_answer", "") or "").startswith("需要您的确认")


# ── 服务启动验证门 (2026-12-17) ──────────────────────────────────────
# 现场: oil-pipe 任务「打开前后端」, agent 发现 run-agent.sh 启动脚本但不执行,
# 只写计划文件就 update_goal(complete), 无任何服务启动、无端口监听证据。
# 新门: 任务涉及启动服务/打开项目时, 要求实际运行证据 (端口监听 / 健康检查),
# 否则拦截 complete, 强制先启动 + 验证。

_SERVICE_STARTUP_TASK_RE = re.compile(
    r"启动|打开.*(?:项|项目前后端|前后端)|服务|端口|run[._-]?agent\.sh|uvicorn|"
    r"npm\s+run\s+dev|java\s+-jar|docker\s+compose|mvn.*jar|python.*main\.py|"
    r"前后端|前端.*启|后端.*启|健康检查|health",
    re.I,
)

_SERVICE_STARTUP_EVIDENCE_RE = re.compile(
    r"LISTEN|监听|listening|200\s*OK|健康检查.*正常|api/v1/health|"
    r"Uvicorn running|Application startup|vite|dev server",
    re.I,
)


def _extract_tool_cmd_text(r: Dict[str, Any]) -> tuple[str, str]:
    """从单条 tool_result 里提取 (command, output_text)。"""
    if not isinstance(r, dict):
        return "", ""
    tc = r.get("tool_call") or {}
    args = tc.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    cmd = str((args if isinstance(args, dict) else {}).get("command") or (args if isinstance(args, dict) else {}).get("code") or "")
    result = r.get("result")
    text = ""
    if isinstance(result, str):
        text = result
    elif isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = []
            for c in content:
                if isinstance(c, dict) and c.get("text"):
                    parts.append(str(c["text"]))
                elif isinstance(c, str):
                    parts.append(c)
            text = "\n".join(parts)
        for key in ("text", "output", "stdout", "data"):
            if isinstance(result.get(key), str):
                text = result[key]
                break
    elif isinstance(result, list):
        parts = []
        for c in result:
            if isinstance(c, dict) and c.get("text"):
                parts.append(str(c["text"]))
            elif isinstance(c, str):
                parts.append(c)
        text = "\n".join(parts)
    return cmd, text


def _extract_current_task_only(task_description: str) -> str:
    """从合并的 task_description 里提取 <当前任务> 片段。

    _task_description_with_prior 会把 prior block + <当前任务> 合并成一段。
    只对 <当前任务> 里的内容做服务启动关键词匹配，避免 prior block 里
    继承来的旧关键词（如"打开""启动"）导致分析类任务被误判为服务启动任务。
    若没有标签（非 chat 入口），回退全文。
    """
    _m = re.search(r"<当前任务>\s*\n?(.*?)\n?</当前任务>", task_description, re.S)
    return _m.group(1).strip() if _m else task_description


def _service_startup_gate(ctx) -> tuple[bool, str]:
    """服务启动验证门 — 任务涉及启动服务/打开项目时, 要求实际运行证据.

    判定:
      - 任务文本命中启动/打开服务关键词 → 需要运行证据
      - tool_results 里有端口监听 (LISTEN/监听) 或健康检查 (200 OK / api/v1/health) 证据 → 放行
      - 无证据 → 拦截 complete, 注入 forced_instructions 强制先启动 + 验证

    【静默处理】只匹配 <当前任务> 片段里的关键词，不匹配 prior block 里的旧关键词，
    避免分析类任务因继承前置服务启动任务的关键词（如"打开""启动"）而被误拦。
    """
    task = str(getattr(ctx, "task_description", "") or "")
    _cur = _extract_current_task_only(task)
    if not _SERVICE_STARTUP_TASK_RE.search(_cur):
        return False, ""

    results = list(getattr(ctx, "tool_results", None) or [])
    # 2026-12-17 checkpoint-truth: 开关开时证据必须「跑绿 + 真实探活 + 输出含监听」,
    # 三者齐备才放行。杜绝 echo/写文件/空端口 lsof 表头骗过门。
    _truth_on = False
    try:
        from core.memory import fact_ledger as _fl_svc
        _truth_on = _fl_svc.enabled()
    except Exception:
        pass
    for r in results:
        tc = (r or {}).get("tool_call") or {}
        if tc.get("name") not in ("execute_shell", "execute_python"):
            continue
        cmd, text = _extract_tool_cmd_text(r)
        if _truth_on:
            # 真实探活命令 + 跑绿回执 + 输出含监听证据, 三者齐备
            try:
                from core.multi_agent_v2.tools.fact_receipt import did_pass as _dp
                _probe = bool(re.search(r"\b(lsof|ss|netstat|curl|nc)\b", cmd, re.I))
                if _probe and _dp(r) is True and _SERVICE_STARTUP_EVIDENCE_RE.search(text):
                    return False, ""  # 客观运行证据, 放行
            except Exception:
                pass
            continue
        # 开关关闭: 保留旧文本正则行为（向后兼容）
        if _SERVICE_STARTUP_EVIDENCE_RE.search(text) or (
            "8101" in cmd and ("curl" in cmd or "lsof" in cmd)
        ):
            return False, ""  # 有运行证据, 放行

    # 无运行证据, 拦截
    nudges = int(getattr(ctx, "_service_startup_nudges", 0) or 0)
    if nudges < 2:
        ctx._service_startup_nudges = nudges + 1
        ctx.forced_instructions = (
            "⚠️ 任务涉及启动服务/打开项目, 但本会话没有端口监听或健康检查证据。\n"
            "请先执行启动命令 (如 run-agent.sh、uvicorn、npm run dev 等),\n"
            "然后用 lsof/curl 验证端口已监听、服务可达,\n"
            "再调用 update_goal(action='complete')。\n"
            "不要只写计划文件就声明完成。"
        )
        ctx.final_answer = ""
        ctx._agent_declared_complete = False
        return True, "service_startup_required"

    ctx.last_error = "服务未启动, 无运行证据"
    ctx.exit_reason = "service_startup_missing"
    ctx.interrupted = True
    return False, "service_startup_missing"


def _postcondition_gate(ctx: RunContext) -> tuple[bool, str]:
    """完成门统一入口 — 原三路检查 + 任务契约 + 子代理结论抽查 + 验证器证据。"""
    # 等待用户确认（waiting_for_user）是非终态：不得被完成门拦截或清空。
    # 放行，让外层循环按 waiting_for_user 收尾，保留 final_answer / clarification_options
    # 供 _is_waiting_handoff 识别，避免被误判为 task 失败。
    if _is_waiting_state(ctx):
        return False, "waiting_for_user_preserved"

    _vb, _vr = _verification_evidence_gate(ctx)
    if _vb:
        return True, _vr

    _sb, _sr = _service_startup_gate(ctx)
    if _sb:
        return True, _sr

    should_continue, reason = _postcondition_gate_inner(ctx)
    if should_continue:
        return should_continue, reason
    # 只有“已经准备收尾”（有 final_answer / 已声明完成）时才追加契约门，
    # 否则每个中间轮都会被误判成“要完成”。
    if not (
        getattr(ctx, "final_answer", None)
        or getattr(ctx, "_agent_declared_complete", False)
    ):
        return should_continue, reason

    _cont, _cont_reason = _completion_contract_gate(ctx)
    if _cont:
        return True, _cont_reason
    # ⑬ 规格交叉核验门 (2026-12-12): 任务书点名的必做执行项（command/test,
    # origin=task）零执行证据不再 None 静默放过；有界催改, 耗尽如实失败
    # quality_check_failed（自动接编排层 L1/L2 回炉通道）
    _sc, _sc_reason = _spec_completeness_gate(ctx)
    if _sc:
        return True, _sc_reason
    _verify, _verify_reason = _subagent_verification_gate(ctx)
    if _verify:
        return True, _verify_reason
    # 反完成度表演门：测试证据绑定 / write_todos 完成证据 / QualityAgent 独立质检
    _te, _te_reason = _test_evidence_gate(ctx)
    if _te:
        return True, _te_reason
    _wt, _wt_reason = _write_todos_evidence_gate(ctx)
    if _wt:
        return True, _wt_reason
    _qa, _qa_reason = _quality_agent_gate(ctx)
    if _qa:
        return True, _qa_reason
    # 最轻的门放最后 (2026-11-23): 清单停在 3/5 却已声明收尾 → 有界催促一次同步
    _stale, _stale_reason = _stale_todos_gate(ctx)
    if _stale:
        return True, _stale_reason
    return should_continue, reason


def _subagent_verification_gate(ctx) -> tuple[bool, str]:
    """主代理汇总子代理结论前，强制抽查可验证事实（有界两次）。"""
    needed, detail, _done, _need = _subagent_verification_status(ctx)
    if not needed:
        return False, ""
    nudges = int(getattr(ctx, "_subagent_verify_nudges", 0) or 0)
    if nudges < 2:
        ctx._subagent_verify_nudges = nudges + 1
        ctx.forced_instructions = (
            "⚠️ 子代理结论未经独立核实，不能直接汇总：\n"
            f"{detail}\n"
            f"至少做 {_need} 次抽查：read_file 子代理引用的源码/文件，或运行测试/命令；"
            "发现事实错误就在最终报告里纠正并注明证据。"
        )
        ctx.final_answer = ""
        ctx._agent_declared_complete = False
        logger.warning(f"子代理结论抽查不足，拦截汇总: {detail[:200]}")
        return True, "subagent_verification_required"
    ctx.last_error = detail
    ctx.exit_reason = "subagent_verification_missing"
    ctx.interrupted = True
    logger.warning(f"子代理结论抽查耗尽纠正次数，如实失败: {detail[:200]}")
    return False, "subagent_verification_missing"


def _stale_todos_gate(ctx) -> tuple[bool, str]:
    """收尾 todo 同步门 (2026-11-23) — 清单停在 3/5 但已声明收尾时，有界催促一次。

    根因 (现场 session 45d35c80): 第 1 轮 write_todos 只更到 3/5，后续轮次实际
    干完了却不再调 write_todos → 底栏「3/5 已完成」永久冻结。门在收尾路径
    （有 final_answer / 已声明完成）发现清单仍有 pending 项时注入一条 forced
    instruction，让模型自行判断「补同步 or 任务已转向」——不自动对账、不造假
    进度。首次命中续跑一轮；预算（per-run 一次）用尽后软放行，不弹窗不判死。

    前置跳过（任一命中 → (False, "")）：
      - 子代理（_is_subagent，与契约门同口径）
      - _verification_blocked 弹窗态（final_answer 是「收手」续接载体，清了会毁弹窗）
      - 无 final_answer 且未声明完成（中间轮不算收尾）
      - 清单两源（ctx.active_todos + 按 sid 的注册表回退）皆空
      - 无 pending 项（口径与底栏 _count_todos 一致: status ∈ completed/done）
    [2026-12-14 永久关闭] 质量门清理：本门只软放行、不参与停机判定，删后仅底栏可能陈旧，
    无真实问题。对照 OpenCode 不需要清单同步门。历史实现保留在 return 之后（不可达）。
    """
    return False, ""
    try:
        if getattr(ctx, "_is_subagent", False):
            return False, ""
        # 2026-11-27 规划模式白名单: 规划模式的 todos 是「计划清单」而非执行进度,
        # 执行类工具被双门禁掉 → 「把进度同步到全部完成」会把清单造假成完成, 跳过。
        if getattr(ctx, "plan_only_mode", False):
            return False, ""
        # 弹窗态保护: 验证门预算用尽已挂「继续修/收手」弹窗，final_answer 是
        # 续接载体（主循环会停在验证门），此时注入的催促永远消费不到还毁载体。
        if getattr(ctx, "_verification_blocked", False):
            return False, ""
        if not (
            getattr(ctx, "final_answer", None)
            or getattr(ctx, "_agent_declared_complete", False)
        ):
            return False, ""

        todos = list(getattr(ctx, "active_todos", None) or [])
        if not todos:
            # 跨轮回退: 续轮 ctx.active_todos 是空的（不恢复），底栏读的正是
            # 这份按 sid 的注册表条目 —— 与底栏口径对齐，治的就是陈旧 3/5。
            _sid = getattr(ctx, "session_id", None)
            if _sid:
                try:
                    from core.multi_agent_v2.tools.tool_registry import (
                        _ACTIVE_TODOS_BY_SID,
                    )

                    todos = list(_ACTIVE_TODOS_BY_SID.get(str(_sid), []) or [])
                except Exception:
                    todos = []
        if not todos:
            return False, ""

        _DONE = ("completed", "done")
        pending = [
            t
            for t in todos
            if isinstance(t, dict) and str(t.get("status", "")).strip() not in _DONE
        ]
        if not pending:
            return False, ""

        if getattr(ctx, "_stale_todos_nudged", False):
            # 预算已尽 → 软放行（不 interrupted、不弹窗、不写 exit_reason）
            return False, ""

        ctx._stale_todos_nudged = True
        _done = len(todos) - len(pending)
        _pend_txt = (
            "; ".join(
                str(t.get("content", ""))[:30]
                for t in pending[:3]
                if str(t.get("content", ""))
            )
            or "…"
        )
        ctx.forced_instructions = (
            f"⚠️ 任务清单仍是 {_done}/{len(todos)} 完成（未完成: {_pend_txt}）。"
            "收尾前：若实际已做完，先调 write_todos 把进度同步到全部完成；"
            "若任务已转向，把清单更新为新任务。此提醒只此一次。"
        )
        ctx.final_answer = ""
        ctx._agent_declared_complete = False
        logger.warning(
            f"收尾 todo 同步门: 清单 {_done}/{len(todos)} 完成仍有 pending → 催促一次同步"
        )
        return True, "todos_not_synced"
    except (
        Exception
    ) as _e:  # 门禁绝不能把主循环搞崩（对照 _verification_evidence_gate）
        logger.debug(f"收尾 todo 同步门跳过: {_e}")
        return False, ""


# ══════════════════════════════════════════════════════════════════════
# 反完成度表演门 (anti-completion-theater gates)
# 2026-12-04: 四道门防止 agent 声称完成但实际无产出/无测试/无计划文件落盘
#   门 1: 计划→git diff 映射 (plan_git_diff) —— 计划点名的文件必须落盘
#   门 2: 测试证据绑定 (test_evidence) —— 新源码需有对应新测试
#   门 3: write_todos 完成证据 (write_todos_evidence) —— completed todo 需工具证据
#   门 4: QualityAgent 独立质检 kick-back (quality_agent) —— 独立 QC 不过不放行
# ══════════════════════════════════════════════════════════════════════


def _git_repo_root() -> Optional[str]:
    """取 git 仓库根目录，不可用时返回 None。"""
    try:
        import subprocess
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return None


def _git_changed_files() -> Optional[set[str]]:
    """返回工作区+暂存区+未跟踪的变更文件相对路径集合（相对 repo root）。
    不可用时返回 None（各门自行软放行，不假阻断）。"""
    root = _git_repo_root()
    if root is None:
        return None
    try:
        import subprocess
        files: set[str] = set()
        for args in (
            ["git", "diff", "--name-only", "HEAD"],
            ["git", "diff", "--cached", "--name-only"],
            ["git", "ls-files", "--others", "--exclude-standard"],
        ):
            try:
                result = subprocess.run(
                    args, capture_output=True, text=True, timeout=10, cwd=root,
                )
                if result.returncode != 0:
                    continue
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if line:
                        files.add(line)
            except Exception:
                continue
        return files
    except Exception:
        return None


def _rel_path(path: str, root: str) -> str:
    """把 path 规范化为相对 repo root 的 POSIX 路径。"""
    path = os.path.expanduser(path)
    abs_path = os.path.abspath(path)
    try:
        return os.path.relpath(abs_path, root).replace(os.sep, "/")
    except ValueError:
        return abs_path


def _extract_plan_file_paths(ctx) -> list[str]:
    """从 plan 步骤里提取点名的文件路径。

    来源：
    1. step.postconditions 中的 `file_exists:/path`
    2. step.description 中的文件路径模式（含扩展名，如 .py/.md/.html/.js）
    """
    root = _git_repo_root() or ""
    files: list[str] = []
    seen: set[str] = set()
    for step in (getattr(ctx, "plan", None) or []):
        for cond in (getattr(step, "postconditions", None) or []):
            if isinstance(cond, str) and cond.startswith("file_exists:"):
                p = _rel_path(cond[12:].strip(), root) if root else cond[12:].strip()
                if p not in seen:
                    seen.add(p)
                    files.append(p)
        desc = getattr(step, "description", "") or ""
        for m in re.finditer(r"(?:~|/|\./)?[\w./-]+\.\w{2,5}", desc):
            p = m.group(0)
            p = _rel_path(p, root) if root else os.path.expanduser(p)
            if p not in seen:
                seen.add(p)
                files.append(p)
    return files


def _file_in_diff(path: str, diff_files: set[str]) -> bool:
    """判断 path 是否在 diff 文件集合里（精确或模糊匹配）。"""
    root = _git_repo_root() or ""
    rel = _rel_path(path, root) if root else os.path.abspath(os.path.expanduser(path))
    if rel in diff_files:
        return True
    for df in diff_files:
        if df == rel or df.endswith("/" + rel) or rel.endswith("/" + df):
            return True
    return False


def _plan_git_diff_gate(ctx) -> tuple[bool, str]:
    """门 1: 计划→git diff 映射。

    计划里点名的文件必须出现在 git diff 中，否则不允许 plan_complete。
    防止 agent 标记计划全部完成却没改任何计划文件（P1-3 现场：plan-named
    文件未动，只有 main_agent.py +38/-2，却声称完成）。
    """
    try:
        if getattr(ctx, "_is_subagent", False):
            return False, ""
        if not getattr(ctx, "plan", None):
            return False, ""
        if not (
            getattr(ctx, "final_answer", None)
            or getattr(ctx, "_agent_declared_complete", False)
        ):
            return False, ""

        plan_files = _extract_plan_file_paths(ctx)
        if not plan_files:
            return False, ""

        diff_files = _git_changed_files()
        if diff_files is None:
            return False, ""

        missing = [f for f in plan_files if not _file_in_diff(f, diff_files)]
        if not missing:
            return False, ""

        nudges = int(getattr(ctx, "_plan_git_diff_nudges", 0) or 0)
        if nudges < 2:
            ctx._plan_git_diff_nudges = nudges + 1
            ctx.forced_instructions = (
                "⚠️ 计划→文件映射不完整，不能声明 plan_complete：\n"
                "计划里点名但未出现在 git diff 中的文件：\n"
                f"{chr(10).join('  - ' + f for f in missing[:5])}\n"
                "请先用 write_file/edit_file 把这些计划文件写出来，再 update_goal(complete)。"
            )
            ctx.final_answer = ""
            ctx._agent_declared_complete = False
            return True, "plan_git_diff_missing"

        ctx.last_error = "计划文件未落盘: " + ", ".join(missing[:5])
        ctx.exit_reason = "plan_git_diff_missing"
        ctx.interrupted = True
        return False, "plan_git_diff_missing"
    except Exception:
        return False, ""


def _has_corresponding_test(source_file: str, test_files: list[str]) -> bool:
    """检查源文件是否有对应的测试文件变更（按 stem 模糊匹配）。"""
    stem = os.path.splitext(os.path.basename(source_file))[0]
    for tf in test_files:
        tf_stem = os.path.splitext(os.path.basename(tf))[0]
        if stem in tf_stem or tf_stem in stem:
            return True
    return False


def _spec_completeness_gate(ctx) -> tuple[bool, str]:
    """⑬ 规格交叉核验门 (2026-12-12, S7 发现⑬ 修复): 任务书「点名的必做项」
    （origin=task 的 command/test 准则）零执行证据时不许静默放行。

    根因: 旧 spec_verify 对这类准则返回 None（「宁漏勿误杀」本是给 LLM 转述值
    留的口子），质检只查「做没做坏」不查「该做的全做没做」→ 任务书 10 条只做了
    5 条也能全门绿（S7 实现天花板现场）。

    No-op 判据（任一命中 → (False, "")）:
      - XIAOLEI_SPEC_CROSSCHECK=off（回滚开关, off 时 mandatory_missing 恒 False）
      - spec_snapshot 无 criteria（P2 关 / 抽取无产物 / NO_SPEC）
      - plan_only_mode（规划模式白名单, 不做契约物检查）
      - _verification_blocked 弹窗态（final_answer 是续接载体, 不许清）
      - 不在收尾路径（无 final_answer 且未声明完成）
      - verdict 无 mandatory_missing 缺项

    有界语义（≤2 次催改, 与 QC 门同口径）:
      - 未耗尽: 判词进 forced_instructions + 清完成声明 → 下一轮补执行
      - 耗尽: exit_reason=quality_check_failed + last_error="质检未通过: {判词}"
        + interrupted=True（主循环消费 (False, …) 收尾, 与 _quality_agent_gate
        耗尽同形）:
        · 子代理: 清 final_answer 如实失败 —— 自动进编排层 L1 原地自修（quality_check_failed
          在 _REWORK_STANDBY_REASONS / _CONTRACT_FAILOVER_REASONS）与 L2 架唤醒
          （sweep_run_end_qc_nodes 剥「质检未通过:」前缀取判词）, 零新增接线;
        · 主代理: 打 _spec_unverified 标记, 弹窗交出口 _mount_quality_check_confirm
          统一挂（「继续修复/就此收手/放行 spec 缺失」三选项, 判词经 last_error
          兜底进「继续修复质检」description）。
    """
    try:
        if not spec_crosscheck_on():
            return False, ""
        if getattr(ctx, "plan_only_mode", False):
            return False, ""
        if getattr(ctx, "_verification_blocked", False):
            return False, ""
        if not (
            getattr(ctx, "final_answer", None)
            or getattr(ctx, "_agent_declared_complete", False)
        ):
            return False, ""
        _snap = getattr(ctx, "spec_snapshot", None)
        if not (isinstance(_snap, dict) and _snap.get("criteria")):
            return False, ""

        from .verify_claim import _deliverable_text as _sc_deliverable_text

        _evidence = build_spec_evidence(ctx, os.getcwd())
        _rep = spec_verify(_snap, _evidence, _sc_deliverable_text(ctx), os.getcwd())
        _missing = [
            (e.get("token") or e.get("value"))
            for e in _rep.get("criteria", [])
            if isinstance(e, dict) and e.get("mandatory_missing")
        ]
        _missing = [str(m) for m in _missing if m]
        if not _missing:
            return False, ""

        _names = "、".join(_missing[:5])
        _verdict = f"规格交叉核验缺项: {_names}（任务书点名, 零执行证据）"
        _blocks = int(getattr(ctx, "_spec_crosscheck_blocks", 0) or 0)

        if _blocks < 2:
            ctx._spec_crosscheck_blocks = _blocks + 1
            ctx.forced_instructions = (
                f"{ctx.forced_instructions}\n\n"
                if getattr(ctx, "forced_instructions", "")
                else ""
            ) + (
                f"【规格交叉核验 · 第 {_blocks + 1} 次催改】{_verdict}。\n"
                "要么补上执行并引用输出为证，要么在交付物里明说该项为何不做；"
                "不许什么都不做就声明完成。"
            )
            ctx._agent_declared_complete = False
            ctx.final_answer = ""
            logger.warning(f"规格交叉核验门: 催改 第 {_blocks + 1} 次 → {_names}")
            return True, "spec_completeness_required"

        # 耗尽: 如实失败（quality_check_failed 自动接通回炉通道 / 出口弹窗）
        ctx.last_error = f"质检未通过: {_verdict}"
        ctx.exit_reason = "quality_check_failed"
        ctx.interrupted = True
        if getattr(ctx, "_is_subagent", False):
            ctx.final_answer = ""
            logger.warning(f"规格交叉核验耗尽: 子代理如实失败 ({_names})")
        else:
            ctx._spec_unverified = True
            logger.warning(
                f"规格交叉核验耗尽: 主代理, 出口挂「继续修/收手」弹窗 ({_names})"
            )
        return False, "quality_check_failed"
    except Exception as _se:
        logger.debug(f"规格交叉核验门跳过: {_se}")
        return False, ""


def _test_evidence_gate(ctx) -> tuple[bool, str]:
    """门 2: 测试证据绑定。

    新增/修改的源代码 .py 文件必须有对应的新增/修改测试文件。
    预存在的测试不计入（只看本次 git 变更里的测试文件）。

    只检查本轮实际通过 write_file/edit_file 写过且出现在 git diff 中的
    源文件，避免把无关的 repo 脏改动（或 /tmp 路径）误判为缺测试。
    [2026-12-14 永久关闭] 质量门清理："没测试"被 completion_contract + selftest + 本门三重判，
    本门最弱（靠 git diff），移除由 contract/selftest 兜底。历史实现保留在 return 后（不可达）。
    """
    return False, ""
    try:
        if getattr(ctx, "_is_subagent", False):
            return False, ""
        if not (
            getattr(ctx, "final_answer", None)
            or getattr(ctx, "_agent_declared_complete", False)
        ):
            return False, ""

        diff_files = _git_changed_files()
        if diff_files is None:
            return False, ""

        root = _git_repo_root() or ""

        # 源文件：本轮写过的 .py 且出现在 git diff 中（排除 tests/）
        tool_results = getattr(ctx, "tool_results", None) or []
        source_files: list[str] = []
        seen_src: set[str] = set()
        for tr in tool_results:
            if not isinstance(tr, dict) or not tr.get("success"):
                continue
            tc = tr.get("tool_call") or {}
            tname = str(tc.get("name", ""))
            targs = tc.get("arguments") or {}
            if tname not in ("write_file", "edit_file"):
                continue
            p = str(targs.get("path", "") or "")
            if not p.endswith(".py") or p.startswith("tests/"):
                continue
            rel = _rel_path(p, root) if root else os.path.abspath(os.path.expanduser(p))
            if rel in seen_src:
                continue
            seen_src.add(rel)
            if rel in diff_files:
                source_files.append(rel)

        # 测试文件：git diff 里新增/修改的 tests/ 下的 .py
        test_files = [
            f for f in diff_files if f.startswith("tests/") and f.endswith(".py")
        ]

        if not source_files:
            return False, ""

        missing_tests = [
            sf for sf in source_files if not _has_corresponding_test(sf, test_files)
        ]
        if not missing_tests:
            return False, ""

        nudges = int(getattr(ctx, "_test_evidence_nudges", 0) or 0)
        if nudges < 2:
            ctx._test_evidence_nudges = nudges + 1
            ctx.forced_instructions = (
                "⚠️ 测试证据缺失，不能声明完成：\n"
                "以下源文件有改动但未看到对应的新测试文件：\n"
                f"{chr(10).join('  - ' + f for f in missing_tests[:5])}\n"
                "请为新增/修改的功能补充对应的测试（在 tests/ 下），再 update_goal(complete)。"
                "预存在的测试不计入，必须是本轮新增或修改的测试。"
            )
            ctx.final_answer = ""
            ctx._agent_declared_complete = False
            return True, "test_evidence_missing"

        ctx.last_error = "测试证据缺失: " + ", ".join(missing_tests[:5])
        ctx.exit_reason = "test_evidence_missing"
        ctx.interrupted = True
        return False, "test_evidence_missing"
    except Exception:
        return False, ""


def _todo_evidence_tokens_simple(text: str) -> set:
    """todo 内容 → 证据匹配 token 集（本地精简版，避免跨模块导入 tool_registry）。"""
    tokens: set[str] = set()
    for run in re.findall(r"[\w一-鿿]+", (text or "").lower()):
        tokens.add(run)
        if len(run) >= 3:
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens - {"txt", "csv", "log", "sh", "bin", "tmp", "new", "old", "ok"}


def _todo_has_evidence_simple(
    content: str, written_ok: list[str], executed_ok: list[str]
) -> bool:
    """判断一条 todo 是否有对应的工具执行证据。"""
    kw = content.lower()
    tokens = _todo_evidence_tokens_simple(content)

    for w in written_ok:
        if kw in w or any(tok in w for tok in tokens):
            return True

    for e in executed_ok:
        if kw in e or any(tok in e for tok in tokens):
            return True

    if re.search(r"跑|运行|执行|测试|验证|自检|验收", content) and executed_ok:
        return True

    return False


def _write_todos_evidence_gate(ctx) -> tuple[bool, str]:
    """门 3: write_todos 完成证据。

    标 completed 的 todo 必须有对应的工具执行证据（write_file/edit_file
    路径匹配或 execute_shell/execute_python 命令匹配）。软提示
    (_evidence_hints) 不够，收尾时必须硬校验。
    """
    try:
        if getattr(ctx, "_is_subagent", False):
            return False, ""
        if not (
            getattr(ctx, "final_answer", None)
            or getattr(ctx, "_agent_declared_complete", False)
        ):
            return False, ""

        todos = getattr(ctx, "active_todos", None) or []
        if not todos:
            return False, ""

        completed_todos = [
            t
            for t in todos
            if isinstance(t, dict) and str(t.get("status", "")).strip() == "completed"
        ]
        if not completed_todos:
            return False, ""

        tool_results = getattr(ctx, "tool_results", None) or []
        written_ok: list[str] = []
        executed_ok: list[str] = []
        for tr in tool_results:
            if not isinstance(tr, dict) or not tr.get("success"):
                continue
            tc = tr.get("tool_call") or {}
            tname = str(tc.get("name", ""))
            targs = tc.get("arguments") or {}
            if tname in ("write_file", "edit_file"):
                p = str(targs.get("path", "") or "")
                if p:
                    written_ok.append(p.lower())
            elif tname in ("execute_shell", "execute_python"):
                c = str(targs.get("command", "") or targs.get("code", "") or "")
                if c:
                    executed_ok.append(c.lower())

        missing_evidence: list[str] = []
        for t in completed_todos:
            content = (t.get("content") or "").strip()
            if not content:
                continue
            if _todo_has_evidence_simple(content, written_ok, executed_ok):
                continue
            missing_evidence.append(content)

        if not missing_evidence:
            return False, ""

        nudges = int(getattr(ctx, "_write_todos_evidence_nudges", 0) or 0)
        if nudges < 2:
            ctx._write_todos_evidence_nudges = nudges + 1
            ctx.forced_instructions = (
                "⚠️ write_todos 完成项缺乏产出证据，不能声明完成：\n"
                "以下标记 completed 的 todo 未检测到对应的写/运行工具记录：\n"
                f"{chr(10).join('  - ' + c for c in missing_evidence[:5])}\n"
                "请先用 write_file/edit_file/execute_shell 产出相应交付物，"
                "再把 todo 标 completed 并 update_goal(complete)。"
            )
            ctx.final_answer = ""
            ctx._agent_declared_complete = False
            return True, "write_todos_evidence_missing"

        ctx.last_error = "write_todos 完成项缺乏证据: " + "; ".join(missing_evidence[:5])
        ctx.exit_reason = "write_todos_evidence_missing"
        ctx.interrupted = True
        return False, "write_todos_evidence_missing"
    except Exception:
        return False, ""


def _run_qa_check_sync(
    content: str, task: str, evidence: str, spec: str, history: str, timeout: int = 15
) -> str:
    """在独立线程中运行 _ai_quality_check（避免与主事件循环冲突）。
    返回 verdict（"" = PASS, 非空 = FAIL 判词）。异常时返回 ""（软放行）。"""
    import threading

    result = {"verdict": None}

    def _run():
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                verdict = loop.run_until_complete(
                    _ai_quality_check(
                        content=content,
                        task=task,
                        evidence=evidence,
                        spec=spec,
                        history=history,
                    )
                )
                result["verdict"] = verdict
            finally:
                loop.close()
        except Exception:
            result["verdict"] = None

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    _v = result["verdict"] or ""
    return _v


def _norm_qc_history(ctx) -> list:
    """把 `ctx._quality_feedback_history` 归一成「结构化 dict 条目」的 list。

    2026-12-10 根因修：门 4（`_quality_agent_gate`）与会内质检（
    `_audit_answer_quality`）曾把这个字段写成**两种形态**——门 4 写
    `str(...) + 判词` 的纯字符串，会内质检读/写 `list[dict]`（`h.get('nudge')`
    等）。一旦门 4 先写过（字符串），会内 `_hist[-8:]` 切到的其实是**字符**，
    `h.get` 落在 `str` 上 → `AttributeError: 'str' object has no attribute 'get'`
    直接崩掉整个 run（"触发质检过后弹窗系统有问题" 的真身）。

    这里统一口径为 list-of-dict；容忍**遗留字符串**形态（老会话盘上还原 /
    旧代码残留）→ 包成单条 raw 条目，永不抛。
    """
    raw = getattr(ctx, "_quality_feedback_history", None)
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        return [{
            "summary": s, "root_cause_category": "", "violated_spec_item": "",
            "evidence": "", "required_fix": "",
        }]
    if isinstance(raw, (list, tuple)):
        out = []
        for h in raw:
            if isinstance(h, dict):
                out.append(h)
            else:
                # 游离标量条目（不该出现）→ 包成 raw 条目，不崩
                out.append({
                    "summary": str(h), "root_cause_category": "",
                    "violated_spec_item": "", "evidence": "", "required_fix": "",
                })
        return out
    return []


def _render_qc_history(ctx) -> str:
    """把 `_quality_feedback_history` 渲染成会内质检 prompt 用的「第N次: 根因=.. 规格=.. 理由=..」行。"""
    items = _norm_qc_history(ctx)[-8:]
    return "\n".join(
        f"- 第{h.get('nudge', '?')}次: 根因={h.get('root_cause_category', '')} "
        f"规格={h.get('violated_spec_item', '')} 理由={str(h.get('summary', ''))[:80]}"
        for h in items
    )


def _qc_verdict_detail(entry) -> str:
    """把一条结构化质检判词条目渲染成「到底哪里没通过」明细行（弹窗/last_error/续跑指令共用措辞）。

    2026-12-10 用户第二次现场：弹窗只给一句 summary，「交付验收未通过，到底是
    哪里没通过？它要把东西说清楚」。`parse_qc_verdict` 拆出的四个字段（根因类别 /
    违反规格项 / 要求修复 / 理由）此前只有 summary 一个进了弹窗，其余全丢。
    现在按「理由 → 根因 → 违反规格 → 要求修复」拼明细，空字段跳过，整体 ≤200 字符
    （弹窗 dim 行宽界）。evidence 与理由同源（parse_qc_verdict 的「理由」字段），不重复带。
    """
    if not isinstance(entry, dict) or not entry:
        return ""
    _parts = [
        ("理由", str(entry.get("summary", "") or "").strip()),
        ("根因", str(entry.get("root_cause_category", "") or "").strip()),
        ("违反规格", str(entry.get("violated_spec_item", "") or "").strip()),
        ("要求修复", str(entry.get("required_fix", "") or "").strip()),
    ]
    _d = "；".join(f"{_k}={_v}" for _k, _v in _parts if _v)
    return _d[:200]


def _quality_agent_gate(ctx) -> tuple[bool, str]:
    """门 4: QualityAgent 独立质检 kick-back。

    对 final_answer 做独立 QC（不含执行者 ReAct 历史），判 FAIL 时打回重做
    （有界重试），耗尽后如实失败（exit_reason=quality_check_failed）。
    """
    try:
        if getattr(ctx, "_is_subagent", False):
            return False, ""
        # 2026-12-04: 验证门/契约门已挂弹窗（_verification_blocked），质检门必须
        # 零调用，与 _audit_answer_quality 口径一致（qc==0 守卫）。
        if getattr(ctx, "_verification_blocked", False):
            return False, ""
        # 测试模式/显式关 → 不发起质检 LLM 调用（与 _audit_answer_quality 口径一致）。
        if not _quality_gate_enabled():
            return False, ""
        # 已在本轮或前轮质检通过，不再重复 QC（_audit_answer_quality 同口径）。
        if getattr(ctx, "_quality_checked", False):
            return False, ""
        if not getattr(ctx, "final_answer", None):
            return False, ""
        if getattr(ctx, "plan_only_mode", False):
            return False, ""

        max_retries = int(getattr(ctx, "_quality_agent_max_retries", 3) or 3)
        retries = int(getattr(ctx, "_quality_agent_retries", 0) or 0)

        if retries >= max_retries:
            ctx.exit_reason = "quality_check_failed"
            ctx.interrupted = True
            return False, "quality_check_failed"

        # QC 只验「本轮自己的任务」：task_description 里可能拼了 <之前的对话>，
        # 上一轮的任务不得当成本轮验收目标（否则答非所问会被误判 FAIL）。
        task_text = strip_agent_scaffold(
            str(getattr(ctx, "task_description", "") or "")
        )
        evidence_text = str(getattr(ctx, "_verification_evidence", "") or "")
        spec_text = str(getattr(ctx, "spec_snapshot", "") or "")
        # 2026-12-10: 统一为结构化 list-of-dict；渲染成会内同款的「第N次: 根因=.. 规格=.. 理由=..」行，
        # 不再 str(list/dict) 出 repr 喂进 prompt。遗留字符串形态也容忍。
        history_text = _render_qc_history(ctx)

        verdict = _run_qa_check_sync(
            content=ctx.final_answer or "",
            task=task_text,
            evidence=evidence_text,
            spec=spec_text,
            history=history_text,
        )

        if verdict == "":
            ctx._quality_checked = True  # PASS: 防止 _audit_answer_quality 重复 QC
            return False, ""  # PASS

        # FAIL → 判词进下轮 forced_instructions（带「交付验收打回」标记，与
        # _audit_answer_quality 的 qc_directive 口径一致，避免两道门文案不一致
        # 导致模型拿不到判词而盲跑重交 → 三连 FAIL 耗尽预算）。
        ctx._quality_agent_retries = retries + 1
        # 2026-12-05 用户拍板：质检门必须过，但拦下时必须讲清原因——
        # 明确标注"执行过程中发现的错误"，不许让 agent 拿不到判词盲跑重交。
        _qc_error_note = (
            "【质检不通过】原因：执行过程中发现的错误（见下方判定）。\n"
            f"执行中发现的错误：{verdict}\n"
        )
        _qc_directive = (
            f"【交付验收打回 · 第 {retries + 1} 次】{_qc_error_note}"
            "【先复述再动手】动手前先用 2-3 句写清楚：上轮为什么没过、违反哪条"
            "规格、根因是什么；然后再写修复动作。不许跳过复述直接换措辞重交。\n"
            "针对上述问题实质修改：不许重复上轮正文、不许只换措辞；"
            "若问题在交付文件里，先 read_file 核对并修好文件内容，再重述交付。"
        )
        ctx.forced_instructions = (
            f"{ctx.forced_instructions}\n\n{_qc_directive}"
            if getattr(ctx, "forced_instructions", "")
            else _qc_directive
        )
        ctx.final_answer = ""
        ctx._agent_declared_complete = False
        # 2026-12-10 根因修：与会内质检同口径，统一写「结构化 list-of-dict」，
        # 不再 str 拼接（旧写法与 _audit_answer_quality 的 list[dict] 读/写相撞，
        # 会让 h.get 落在切片字符上崩掉整个 run）。容忍遗留字符串形态。
        _qc_entry = parse_qc_verdict(verdict)
        _qc_entry["nudge"] = retries + 1
        _qc_hist = _norm_qc_history(ctx)
        _qc_hist.append(_qc_entry)
        ctx._quality_feedback_history = _qc_hist[-8:]

        # 耗尽：如实失败，落 quality_gate 账本（与 _audit_answer_quality 口径一致）。
        # _ledger_log 是 _apply_orch_ledger_attribution 内闭包，此处（模块级函数）
        # 不可达，故直接调用 append_entry（与 _ledger_log 同一落盘入口，补丁可拦截）。
        if retries + 1 >= max_retries:
            ctx.exit_reason = "quality_check_failed"
            ctx.interrupted = True
            try:
                from core.memory.conversation_ledger import append_entry as _ae

                _uid = str(getattr(ctx, "user_id", "") or "") or "default_user"
                _sid = str(
                    getattr(ctx, "_session_id", None)
                    or getattr(ctx, "session_id", None)
                    or ""
                )
                _ae(
                    _uid,
                    _sid,
                    "system",
                    f"交付验收未通过（已催改 {retries + 1} 次）"
                    f"——执行过程中发现的错误，质检不通过: {verdict}",
                    task=task_text[:200],
                    tool="quality_gate",
                    tool_success=False,
                    tool_args=str(task_text)[:200],
                    full=True,
                )
            except Exception:
                pass
            return False, "quality_check_failed"

        # 未耗尽：打回重做
        return True, "quality_check_failed"
    except Exception:
        return False, ""


def _postcondition_gate_inner(ctx: RunContext) -> tuple[bool, str]:
    """产出型任务完成门 — 单一入口，三路检查后决定是否允许退出。

    合并原 5 处分散逻辑（工具内 observe + plan 门 + 轮末门 + stall guard + P0-prodgate）
    为统一入口，调用方只需判断返回值，无需各自做条件判断。

    Returns:
        (should_continue, reason):
          should_continue=True → 继续循环（exit blocked），reason 是注入给 LLM 的 instruction
          should_continue=False → 可以退出，reason 是放行原因
    """
    # ═══════════════════════════════════════════════════════════
    # 路1: stall guard — 连续 N 轮无实质进展则 blocker 式收尾
    # ═══════════════════════════════════════════════════════════
    _blocked_streak = getattr(ctx, "_blocked_streak", 0)
    if _blocked_streak >= 3:
        _br = getattr(ctx, "_blocked_reason", "")
        if not getattr(ctx, "final_answer", None):
            ctx.final_answer = (
                f"⚠️ 任务被阻塞（连续 {_blocked_streak} 轮相同阻塞条件）：{_br}\n"
                f"已完成的进度已保留，可人工介入后继续。"
            )
        ctx.interrupted = True
        ctx.exit_reason = "agent_declared_blocked"
        logger.info(
            f"Agent declared blocked x{_blocked_streak} → finalizing: {_br[:80]}"
        )
        return True, "stall_guard_blocked"

    # ═══════════════════════════════════════════════════════════
    # 路2: plan 路径 — 交付物齐才放行
    # ═══════════════════════════════════════════════════════════
    if ctx.plan:
        if not getattr(ctx, "final_answer", None):
            return False, ""
        if ctx.react_depth < 3:
            return False, ""

        _done = sum(1 for s in ctx.plan if s.status == "done")
        if _done >= len(ctx.plan):
            # 计划全部完成 → 检查所有步骤的 postconditions 是否全部满足
            _all_satisfied = True
            for step in ctx.plan:
                if not step.postconditions:
                    continue
                for cond in step.postconditions:
                    if cond.startswith("file_exists:"):
                        if not os.path.exists(os.path.expanduser(cond[12:])):
                            _all_satisfied = False
                            break
                    elif cond.startswith("tool_called:"):
                        _required = cond[12:]
                        _called = any(
                            r.get("tool_call", {}).get("name") == _required
                            and r.get("success")
                            for r in ctx.tool_results
                        )
                        if not _called:
                            _all_satisfied = False
                            break
                if not _all_satisfied:
                    break
            if _all_satisfied:
                # 计划全部完成 + postconditions 全满足 → 先过数据 grounding 门再放行
                _blk, _ = _data_reference_gate(ctx)
                if _blk:
                    return True, "data_reference_missing"
                _cov_blk, _cov_reason = _coverage_gate_block(ctx)
                if _cov_blk:
                    return True, _cov_reason
                if _cov_reason == "coverage_warning":
                    return False, _cov_reason
                # 门 1: 计划→git diff 映射 —— 计划点名的文件必须落盘
                _pgd_blk, _pgd_reason = _plan_git_diff_gate(ctx)
                if _pgd_blk:
                    return True, _pgd_reason
                return False, "plan_complete"
            # postconditions 不满足 → 拦截，要求重新产出
            _unsat_step = next(
                (
                    s
                    for s in ctx.plan
                    if s.postconditions
                    and not all(
                        (
                            cond.startswith("file_exists:")
                            and os.path.exists(os.path.expanduser(cond[12:]))
                        )
                        or (
                            cond.startswith("tool_called:")
                            and any(
                                r.get("tool_call", {}).get("name") == cond[12:]
                                and r.get("success")
                                for r in ctx.tool_results
                            )
                        )
                        for cond in s.postconditions
                    )
                ),
                None,
            )
            ctx.forced_instructions = (
                f"⚠️ 计划已标记全部完成，但后置条件未满足。"
                f"请确保: {_unsat_step.postconditions if _unsat_step else '所有后置条件'} 全部满足后重新声明完成。"
            )
            if not _is_waiting_state(ctx):
                ctx.final_answer = ""
            return True, "plan_postcondition_unmet"

        # 计划未完成 → 检查待执行步骤的后置条件
        _pending = ctx.plan[_done]
        if _pending.postconditions:
            _satisfied = True
            for cond in _pending.postconditions:
                if cond.startswith("file_exists:"):
                    if not os.path.exists(os.path.expanduser(cond[12:])):
                        _satisfied = False
                        break
                elif cond.startswith("tool_called:"):
                    _required = cond[12:]
                    _called = any(
                        r.get("tool_call", {}).get("name") == _required
                        and r.get("success")
                        for r in ctx.tool_results
                    )
                    if not _called:
                        _satisfied = False
                        break
            if not _satisfied:
                _tool = (
                    _pending.tool_names[0] if _pending.tool_names else "一个合适的工具"
                )
                ctx.forced_instructions = (
                    f"⚠️ 计划还有 {len(ctx.plan) - _done} 步未完成（共 {len(ctx.plan)} 步）。"
                    f"请先完成: {_tool}"
                )
                if not _is_waiting_state(ctx):
                    ctx.final_answer = ""  # 清空，让下一轮 LLM 重新产出
                return True, "plan_incomplete"
        # 后置条件全满足或无后置条件 → 先过数据 grounding 门再放行
        _blk, _ = _data_reference_gate(ctx)
        if _blk:
            return True, "data_reference_missing"
        _cov_blk, _cov_reason = _coverage_gate_block(ctx)
        if _cov_blk:
            return True, _cov_reason
        if _cov_reason == "coverage_warning":
            return False, _cov_reason
        return False, "plan_deliverable_ok"

    # ═══════════════════════════════════════════════════════════
    # 路3: 无 plan 路径 — P0-prodgate + interim statement 拦截
    # ═══════════════════════════════════════════════════════════
    if not getattr(ctx, "_agent_declared_complete", False):
        return False, ""

    # P2-1: 分析覆盖率门 — 在"零交付/产出型"判定之前查, 只读子代理的正文答案
    # 也走这里 (它们没有 write_file, 答案就在 final_answer/_pending_reply)。
    _cov_blk, _cov_reason = _coverage_gate_block(ctx)
    if _cov_blk:
        return True, _cov_reason
    if _cov_reason == "coverage_warning":
        return False, _cov_reason

    # 3a. 产出型任务必须检查是否有实际交付物
    _tp = getattr(ctx, "task_progress", None)
    # 2026-10-29 (9c9154f5 真机): 委派任务入账点 — 主代理 task/orchestrate
    # 结果里 <did_write> 路径, 若被主代理自己 read_file/execute_shell 回读过,
    # 即算"已核实的委派交付物"。在门判定前扫一次 (幂等, 临时根不入账)。
    _record_delegated_deliverable(ctx)
    _deliverable_ok = getattr(
        ctx, "_deliverable_verified", False
    ) or _has_real_deliverable(ctx)
    # 2026-10-28: 分类只看**用户原任务** (`_classification_task` 优先 `_goal_anchor`)。
    # 旧写法直接拿 `ctx.task_description`, 而子代理那份是 persona 拼接体 —— 里面
    # 写满 write/create/report/output, 于是"只回答一个字"也被判产出型, 必写文件。
    _td = _classification_task(ctx)[:300]

    _negates_file = any(neg in _td for neg in _PROD_NEGATIONS)
    # 2026-11-11 (session 55a72461): 现场根因位点 — 「不要改写」被单字 写/改 命中
    # 误判产出型, 零交付门逼一个不存在的 write_file。否定语境过滤走 _production_hits_unnegated。
    _is_production = (not _negates_file) and _production_hits_unnegated(_td)

    if not _is_production:
        # 非产出型任务（查询、问答）→ 直接放行
        return False, "non_production"

    if _deliverable_ok:
        # 已有交付物验证 → 先过数据 grounding 门再放行
        _blk, _ = _data_reference_gate(ctx)
        if _blk:
            return True, "data_reference_missing"
        return False, "deliverable_verified"

    # 3b. 产出型任务但零交付 → 拒绝完成，逼 LLM 写文件
    _candidate = (getattr(ctx, "_agent_complete_reason", "") or "").strip() or (
        getattr(ctx, "_pending_reply", "") or ""
    ).strip()

    # 3a'. 节点自己的 prompt 明确"不要写文件 / 不要用工具" → 正文即答案
    # （⑤ run 1793164597 / ⑦ run 1793182131：模型照做不落盘，却被零交付门驳回，
    #  编排在中间节点断掉）。这里保留模型正文，绝不假完成（exit_reason 明确写出来）。
    if _task_forbids_file_output(_td):
        if not ctx.final_answer:
            # 模型说的话就是本节点的答案（⑤/⑦ 现场：正文完整、只是没落盘）
            ctx.final_answer = _last_assistant_text(ctx) or _candidate
        ctx.exit_reason = "completed_with_answer"
        return False, "task_forbids_file_output"

    # 中间态声明拦截（"Let me check..." / "接下来我..."）
    if ctx.final_answer and _is_interim_statement(_candidate):
        logger.info(
            "Agent 声明完成但候选答案是中间态声明，拒收 → 交给总结兜底: "
            f"{_candidate[:80]!r}"
        )
        ctx.forced_instructions = (
            "你的上一句是'接下来/让我去...'的中间态声明，不是结论。"
            "请基于已有工具结果直接给出最终答案（结论+证据），"
            "不要再宣布下一步。"
        )
        ctx._agent_declared_complete = False
        return True, "interim_statement_rejected"

    # 零交付兜底 → 写入失败
    if not ctx.final_answer:
        # 2026-10-22 mini6: 只读 agent（explore/analyze）**调不了** write_file,
        # "零交付物"这道门对它不可满足 —— 这里必须改判"实质正文即答案",
        # 否则它会带着 1890 字报告被判 missing_deliverable, 主代理只能自己重做。
        # 2026-10-28 (Run 4 会话 4fe9e790b52f): 判据升级为"最优可得正文" —
        # 完成声明可能只有 70 字（"已具备素材…"），完整分析在最后一条
        # assistant 正文里; 只看声明会漏放。
        _ro_best = (
            _candidate
            if _has_substantive_answer(_candidate)
            else (_last_assistant_text(ctx) or _candidate)
        )
        if _agent_cannot_write(ctx) and _text_answer_acceptable(ctx, _ro_best):
            ctx.final_answer = _ro_best
            ctx.exit_reason = "completed_with_answer"
            logger.info(
                "只读 agent + 实质正文 → 免交付物放行 (completed_with_answer), "
                "落盘由 spawn 代笔"
            )
            return False, "readonly_agent_text_answer"
        # 2026-10-28 (Run 4): 只读代理 + 薄声明 + 有只读采集证据 → 注入一次
        # "输出完整正文"的纠正指令 (continue 极性, 与 interim_statement 同款),
        # **不许**用"必须 write_file 落盘"驳回 —— 那是它做不到的指令, 逼下去
        # 只有重读循环 (mini6) 或下一发 LLM 慢调用超时 (d35d5f655b17)。
        if (
            _agent_cannot_write(ctx)
            and not getattr(ctx, "_readonly_text_nudged", False)
            and _readonly_collect_evidence_ok(ctx)
        ):
            ctx._readonly_text_nudged = True
            # P1: 只读代理文本交付 → 事后诊断，不再每轮硬逼"立即输出完整结论"。
            # 标记 _readonly_text_nudged 已置 True，后续轮次不再重注；
            # 只读代理的"正文即交付物"已由 system prompt（explore/analyze 角色描述）说明，
            # 无需循环内 forced_instructions 重复叮嘱（对齐 OpenCode：角色边界靠 system，不靠 nudge）。
            logger.info("只读代理文本交付（仅诊断，不强制注入）: 回复正文即交付物")
            ctx._agent_declared_complete = False
            logger.info(
                "只读 agent 声明过薄 → 注入'输出完整正文'指令 "
                "(readonly_needs_full_text)"
            )
            return True, "readonly_needs_full_text"
        # 2026-10-28: 驳回时**不许把模型的答案换成系统话术**。旧代码把
        # ctx.final_answer 直接写成"给模型看的指令", 用户屏幕上看到的就是
        # "⚠️ 你声明任务完成, 但系统中没有交付物写入记录…" —— 模型说过的话全丢。
        # 现在保留模型最后一条非空正文 (退而用完成声明里的理由), 后面追加一行驳回说明;
        # 完全没有正文时才只剩说明。exit_reason 仍是 missing_deliverable (绝不假完成)。
        # 只读代理的驳回话术单独措辞: "先用 write_file 落盘"对它是不可满足指令,
        # 打进 handoff 会误导主代理去重派一个同样写不了文件的代理。
        if _agent_cannot_write(ctx):
            _gate_note = (
                "⚠️ 未通过完成门：只读代理无法 write_file 落盘，"
                "完整回复正文即交付物（系统会代笔存档）。"
            )
        else:
            _gate_note = (
                "⚠️ 未通过完成门：系统中没有交付物写入记录"
                "（产出型任务需先用 write_file 落盘，再 update_goal(action='complete')）。"
            )
        _kept = (_last_assistant_text(ctx) or _candidate).strip()
        ctx.final_answer = f"{_kept}\n\n{_gate_note}" if _kept else _gate_note
        ctx.interrupted = True
        ctx.exit_reason = "missing_deliverable"
        return True, "zero_deliverable_blocked"

    # 退出前最后一道数据 grounding 门（报告型任务必须引用实抓数据）
    _blk, _ = _data_reference_gate(ctx)
    if _blk:
        return True, "data_reference_missing"
    return False, "production_complete"


def _check_postcondition_exit_guard(ctx: RunContext) -> bool:
    """旧接口 — 向后兼容，委托给 _postcondition_gate。"""
    should_continue, _ = _postcondition_gate(ctx)
    return should_continue


class ReActCoreMiddleware(BaseMiddleware):
    """ReAct 核心循环：LLM 自主决定调工具还是直接回答"""

    def _get_prefix(self, ctx: RunContext) -> str:
        """从上下文获取Agent前缀"""
        if hasattr(ctx, "_chain") and ctx._chain and hasattr(ctx._chain, "_agent"):
            agent = ctx._chain._agent
            return _get_prefix(agent)
        return ""

    async def on_start(self, ctx: RunContext) -> None:
        """on_start 时发现全部工具并缓存，不做任务筛选"""
        from core.multi_agent_v2.tools.tool_registry import (
            _SANDBOX_TOOL_DEFS,
            get_tool_registry,
        )

        reg = get_tool_registry()

        try:
            await asyncio.wait_for(reg.discover_all(), timeout=15)
            ctx._tool_cache = list(reg._tools.values())
            n_builtin = sum(1 for t in ctx._tool_cache if t.server == "__builtin__")
            n_mcp = len(ctx._tool_cache) - n_builtin
            logger.info(
                f"工具发现完成: {len(ctx._tool_cache)} 个 ({n_builtin} 内置 + {n_mcp} MCP)"
            )
        except asyncio.TimeoutError:
            discovered = list(reg._tools.values())
            if discovered:
                ctx._tool_cache = discovered
                logger.info(
                    f"工具发现部分超时，使用已注册的 {len(ctx._tool_cache)} 个工具"
                )
            else:
                ctx._tool_cache = list(_SANDBOX_TOOL_DEFS)
                logger.warning("工具发现完全超时，仅用内置工具")
        except Exception as e:
            ctx._tool_cache = list(_SANDBOX_TOOL_DEFS)
            logger.debug(f"工具发现异常: {e}")

    async def on_llm_invoke(self, ctx: RunContext) -> None:
        """每轮 LLM 调用"""
        # 2026-11-18 方案 A: 到轮次上限但 goal-round 续轮还活着 → 继续给 LLM 机会
        # (有界, 见 _goal_round_active 的 _GOAL_ROUND_MAX_EXTENSION 封顶)。
        if ctx.interrupted or (
            ctx.react_depth >= ctx.max_iterations and not _goal_round_active(ctx)
        ):
            return

        # 防御：确保 task_description 是字符串
        if not isinstance(ctx.task_description, str):
            ctx.task_description = (
                str(ctx.task_description) if ctx.task_description else ""
            )

        from core.engine.llm_backend import get_llm_router

        # 2026-10-20: 在飞计数供首调预算使用 (自适应 + 并发排队补偿)
        global _LLM_INFLIGHT

        router = get_llm_router()
        if not router.is_available():
            logger.error("❌ LLM 不可用")
            ctx.interrupted = True
            ctx.last_error = "LLM 不可用"
            # 2026-12-18 (goal-continue P0-A e2e 实跑暴露): LLM 全后端不可用的收尾
            # 必须落 exit_reason —— 口径与 mock 退避耗尽收尾 (llm_error, 见本文件
            # 6819 行一带) 一致。旧代码只置 interrupted/last_error, exit_reason 留空 →
            # goal-continue 弹窗 P0-A 归因表 (下方 _GOAL_CONTINUE_EXIT_LINES) 查不到
            # "llm_error": "模型调用失败" → 「未完成原因」判词行丢失, 用户只看到任务名。
            ctx.exit_reason = "llm_error"
            return

        ctx.iteration = ctx.react_depth

        # ── 任务感知工具筛选（首轮筛选后缓存复用）──
        tool_cache = getattr(ctx, "_tool_cache", None) or []
        if tool_cache:
            filtered = getattr(ctx, "_filtered_tools", None)
            if filtered is None:
                from core.multi_agent_v2.tools.tool_registry import get_tool_registry

                reg = get_tool_registry()
                try:
                    # 项目分析任务：不再限制工具，LLM 自主决定
                    # Phase 1+2 的数据已在 task_description 中提供
                    # 2026-11-08: 全量暴露 — max_tools 默认 None 不切片,
                    # 内置 shell/file/web 工具不再被 MCP 前置挤出 LLM 视野。
                    filtered = await reg.get_tools_for_task(
                        ctx.task_description,
                        max_tools=_MAX_TOOLS_DEFAULT,
                        allowed=ctx.allowed_tools,
                        disallowed=ctx.disallowed_tools,
                        tool_preference=ctx.tool_preference,
                        platform=getattr(ctx, "platform", "") or "",
                    )
                except Exception:
                    filtered = (
                        tool_cache
                        if _MAX_TOOLS_DEFAULT is None
                        else tool_cache[:_MAX_TOOLS_DEFAULT]
                    )
                ctx._filtered_tools = filtered

            # 构建工具定义列表
            raw_defs = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                    "_server": t.server,
                    "_tool_name": t.tool_name,
                }
                for t in filtered
            ]

            # 2026-11-20 (plan-only) 可见层门: 规划模式把执行类工具从 LLM 工具表
            # 里剔掉 (edit_file/execute_shell/execute_python/task/orchestrate,
            # strict 模式收紧更多) — 第一道防线; 执行层 tool_executor 的
            # plan_mode_exec_gate 是兜底 (看不到的 + 看到的都越不了线)。
            if getattr(ctx, "plan_only_mode", False):
                from .plan_mode_gate import plan_mode_visibility_blocked as _pvb

                _plan_blocked = set(_pvb())
                if _plan_blocked:
                    raw_defs = [
                        d
                        for d in raw_defs
                        if d["function"]["name"] not in _plan_blocked
                    ]

            # 模型感知 Schema 适配
            from core.multi_agent_v2.tools.schema import get_schema_adapter

            adapter = get_schema_adapter(ctx.model_override)
            ctx.tool_defs = adapter.adapt(raw_defs)

            # 货架披露 (XIAOLEI_TOOL_SHELF=1, 默认 off = 全量平铺老行为):
            # 非内置工具 (MCP/插件) 完整 schema 藏起, 换成货架目录 (每 server 一行
            # "共 N 件, 展示 M 件" + 轮转签名行) + 一个 tool_search 伪工具按需展开。
            # 内置工具永远进表 (承重); 执行期 lookup_server 靠 ctx._tool_cache 兜底,
            # 藏起 schema 不断执行。红线: 渲染只读内存 (纯函数), 不查库/不 subprocess。
            from core.multi_agent_v2.tools.tool_shelf import (
                SERVER_BUILTIN,
                SHELF_PSEUDO_TOOL,
                build_shelf_listing,
                build_tool_search_def,
                shelf_on,
            )

            if shelf_on():
                _nb_filtered = [
                    t
                    for t in filtered
                    if "stub" not in (getattr(t, "tags", None) or [])
                    and (getattr(t, "server", "") or "") != SERVER_BUILTIN
                ]
                if _nb_filtered:
                    _nb_names = {t.name for t in _nb_filtered}
                    _shelf_text = build_shelf_listing(_nb_filtered)
                    _kept = [
                        d
                        for d in ctx.tool_defs
                        if d.get("function", {}).get("name", "") not in _nb_names
                    ]
                    _shelf_def = build_tool_search_def()
                    _shelf_def["function"][
                        "description"
                    ] += f"\n<shelf>\n{_shelf_text}\n</shelf>"
                    ctx.tool_defs = _kept + [_shelf_def]
                    ctx._shelf_state = {
                        "tools": list(_nb_filtered),
                    }
                    logger.info(
                        "货架披露: %d 个非内置工具 → 1 目录 + tool_search (承重内置常备)",
                        len(_nb_names),
                    )
            # ponytail + deepseek 对齐：不隐藏工具（真实测试：隐藏后 LLM 惯性再调 →
            # 调用被 valid_names 蒸发零反馈 → 空转 8 轮）。数据足够靠 forced_instructions
            # 引导（"直接 write_file"），调了也只多一次无害请求，不再静默蒸发。
        else:
            ctx.tool_defs = None

        if not ctx.tool_defs:
            logger.warning("⚠️ 无可用工具 — LLM 将无法调用工具，只能文字回复")
            if ctx.react_depth == 0:
                print(f"    \033[1;31m⚠️ 无可用工具，LLM 只能文字回复\033[0m")

        # 构建消息 — 注入计划进度让 agent 知晓已完成/未完成步骤
        plan_context = steps_summary(ctx) if ctx.plan else ""

        _task_flags = getattr(ctx, "_task_flags", None)
        if _task_flags is None:
            _task_flags = _derive_task_flags(ctx.task_description)
            ctx._task_flags = _task_flags

        # Tool 过滤：桌面报告已就绪 → 隐藏 execute_python
        if _task_flags.get("desktop_save") and ctx.tool_defs:
            ctx.tool_defs = [
                t
                for t in ctx.tool_defs
                if t.get("function", {}).get("name") != "execute_python"
            ]

        # ── 按任务类型组装提示词模块 ──
        builder = get_builder()

        # ponytail: 角色 .md 定义优先于系统 base
        if getattr(ctx, "personality_prompt"):
            modules = []
            if _task_flags.get("code"):
                modules.append("code_gen")
                if _task_flags.get("game"):
                    modules.append("game_dev")
            if _task_flags.get("report"):
                modules.append("report")
            # T3 (2026-11-30): 谜题 playbook 与 persona 无关, 两分支都注入。
            if _task_flags.get("puzzle"):
                modules.append("puzzle_playbook")
        else:
            modules = ["base"]
            if _task_flags.get("code"):
                modules.append("code_gen")
                if _task_flags.get("game"):
                    modules.append("game_dev")
            if _task_flags.get("report"):
                modules.append("report")
            # T3 (2026-11-30): 谜题/网格补全类 → 注入 5 步 playbook (假设定量检验 /
            # 级联补全到不动点 / 枚举残块 / self_check 不变量 / 残块进交接块)。
            if _task_flags.get("puzzle"):
                modules.append("puzzle_playbook")

        # ponytail: task guidance now lives in tools/task.txt LLM gets it via tool definition
        # (no need to inject into system prompt separately)

        # OpenCode 风格 (2026-12-10): 工具连续失败不再从 tool_defs 物理摘除。
        # 失败结果直接喂回 LLM 让它自纠（OpenCode tool-runtime.ts dispatch →
        # DispatchResult type:"error"）; 唯一总预算刹车是 stall guard
        # (idle_round_limit, 对齐 OpenCode MAX_STEPS_PROMPT "Tools are disabled
        # until next user input")。旧 _compute_dead_tools 把"语法难摸清的探查类
        # 工具"在第 4 次失败后剥夺, agent 物理上无法再试, 1a210f28 Ego 语法
        # 连错 4 次后该工具消失, 是"工具一直出错就不执行了"的根因。

        # ── per-goal 轮次（deepseek-harness: maxGoalRounds 属于 goal 定义，按任务类型设定）──
        # agent 声明机制就位后，更高上限只影响"未声明完成"的兜底路径，不会拖慢正常收尾
        if _task_flags.get("project_analysis"):
            ctx.max_iterations = max(ctx.max_iterations, 50)  # 2026-11-18 方案 A: 15→50
            # 2026-10-08 修复 (Bug D): 主代理接盘做项目分析时, 注入探索纪律模块,
            # 约束"别在同一目录反复 find/ls / 别重复读文件 / 够用就产出 / 接 partial 别重做"。
            # 文案来源 analyze.txt 的"项目探索策略 + 禁止行为"块, 泛化后独立成 system 模块。
            modules.append("explore_discipline")
        if (
            _task_flags.get("report")
            or _task_flags.get("code")
            or _task_flags.get("game")
        ):
            ctx.max_iterations = max(ctx.max_iterations, 50)  # 2026-11-18 方案 A: 15→50
        if _task_flags.get("puzzle"):
            # T3 (2026-11-30): 网格补全任务轮次需求高 (假设×样例 定量检验 + 级联补全),
            # 同样抬到 50 — ARC-14 现场 44 次重推就死在轮次预算上。
            ctx.max_iterations = max(ctx.max_iterations, 50)

        if ctx.plan:
            modules.append("plan")
        if ctx.forced_instructions or ctx.warnings:
            modules.append("debug")
        # 2026-11-07: 决策点行为契约（常驻, 两个分支都带）— 路径抉择/工具连挂/同参重复时
        # 给 ≥2 编号方案让用户挑, 不替用户自决; 措辞对齐 DecisionPointMiddleware 的模板
        # (检测器漏检时靠它兜底, 编号行满足 parse_numbered_options 正则 → 弹窗自动出现)。
        modules.append("decision_points")
        # 2026-11-08 D7: MCP/Skill 配置知识模块（常驻）— 治 LLM 把配置路径猜成
        # Claude Code 的 ~/.agents/mcp.json（项目里不存在），三入口/重启时序都在这。
        modules.append("mcp_config")
        # 2026-11-16: Harness 能力清单（常驻）— 对齐 OpenCode system.txt 的 "# Harness":
        # 告诉模型系统会自动兜底什么(验证门/覆盖门/压缩/dead_tool/后台收口/弹窗)、
        # 被拦时该怎么配合。否则模型不知道自己的能力, 遇到拦截只会盲目重试或假完成。
        # 静态 system 知识, 不是循环内 nudge(避免模型进入"被纠错"状态)。
        modules.append("harness")
        # P1 (2026-11-15): 思考模式条件注入 — 仅当 ctx.thinking_mode 为 True 时
        # 加载 system/thinking.txt（<thinking> 框架），否则不注入。
        if getattr(ctx, "thinking_mode", False):
            modules.append("thinking")
        elif _thinking_log_enabled():
            # P0-7 (2026-11-30): /think 没开但思考落盘门开着 → 注入轻量思考指令
            # (1–3 句 <thinking>)，让普通模型也把推理说出口，_thinking_persist
            # 才有实质内容可记 (否则普通模型只落个空壳)。与落盘共用
            # XIAOLEI_THINKING_LOG 一个开关：关落盘 = 也撤指令。
            # 完整四问框架仍只走 /think (thinking_mode=True → "thinking")。
            modules.append("thinking_lite")
        # 2026-11-20 (plan-only): 规划模式 — 每轮 system 前缀注入 plan_only 模块
        # (只写计划/零副作用/只读探查允许/update_goal(complete) 收尾); L4 压缩后
        # context_budget._set_replay_instructions 按同一 ctx.plan_only_mode 重注入。
        if getattr(ctx, "plan_only_mode", False):
            modules.append("plan_only")

        system_content = builder.assemble_system(modules)

        # ponytail: system architecture awareness block
        system_content += "\n\n" + builder.load("blocks/architecture")

        # 2026-11-20 (plan-only): plan_only.txt 写「系统提示会给出路径」— 把
        # 具体计划文件路径 (唯一写通道) 落到 system, 每轮可见。
        if getattr(ctx, "plan_only_mode", False):
            from .plan_mode_gate import plan_file_path as _plan_fp
            from .plan_mode_gate import plan_mode_strict as _plan_strict

            _pf = _plan_fp(getattr(ctx, "session_id", "") or "")
            _pf_note = (
                "\n\n## 规划模式·本轮强制\n"
                f"- 计划文件路径 (唯一写通道, write_file 只能写它): {_pf}\n"
                "- 完成判据: 计划写完 + update_goal(complete) 收尾; 之后用户在弹窗里"
                " 决定 执行/不执行/补充。\n"
            )
            if _plan_strict():
                _pf_note += "- strict 模式 (XIAOLEI_PLAN_STRICT): 零工具纯文本, 只允许 write_todos / update_goal / 写计划文件。\n"
            system_content += _pf_note

        # C4 / JSONL 单一真相源 — ReAct 记忆注入（每 run 只一次，首轮 react_depth==0）。
        # 切回旧会话 / 说"继续"而**没有**走 -c 自动续接时，把该会话的 JSONL 事件流
        # + run_state 耐久状态（restore_session）注入 system，让 LLM "记得"本会话
        # 之前做过什么。门控见 _maybe_restore_memory_block；失败降级为"不注入"。
        _restore_block = _maybe_restore_memory_block(ctx)
        if _restore_block:
            system_content += f"\n\n{_restore_block}"

        try:
            from core.engine.llm_backend import get_llm_router as _get_router

            _r = _get_router()
            if _r and _r.is_available():
                _bn = getattr(_r.backend, "backend_name", "") or "unknown"
                _mm = getattr(_r.backend, "get_model", lambda: "")()
                system_content += (
                    f"\n<model_identity>你的底层推理模型: 提供商 {_bn}、模型 {_mm}。"
                    f"用户问模型/提供商时如实告知; 身份仍是小雷版编程助手。</model_identity>"
                )
                # P2-5: 注入 <model_capabilities> — 让 LLM 知道自己的能力边界，
                # 按能力分档调整行为（thinking / temperature / max_tokens / 工具调用）。
                try:
                    from core.engine.llm_backend import probe_capabilities

                    _caps = probe_capabilities(_mm)
                    _cap_parts = []
                    if _caps.get("reasoning"):
                        _cap_parts.append("支持 thinking 推理标签")
                    if _caps.get("passthrough"):
                        _cap_parts.append("透传型模型（参数可能被 provider 忽略）")
                    if _caps.get("vision"):
                        _cap_parts.append("支持视觉输入")
                    if _caps.get("max_tokens"):
                        _cap_parts.append(f"max_tokens 上限 {_caps['max_tokens']}")
                    if _caps.get("temperature_omitted"):
                        _cap_parts.append(
                            "temperature 字段由 provider 管理，不必显式传"
                        )
                    if not _caps.get("available"):
                        _cap_parts.append("【当前不可用】API key 未配置，请求将失败")
                    if _cap_parts:
                        system_content += (
                            f"\n<model_capabilities>模型能力: {'; '.join(_cap_parts)}。"
                            f"按能力分档行事，超出能力的参数/行为自动降级。</model_capabilities>"
                        )
                except Exception:
                    pass
        except Exception:
            pass

        # ponytail: 注入项目根路径，防 LLM 路径幻觉
        # 刀 2 (2026-10-11, 对齐 OpenCode getEnvironmentInfo): 每轮重喂 "地图" —
        # 真实 cwd + 顶层目录树 (前 2 层, 缓存防每轮重算)。LLM 忘了真实仓库根在哪
        # (路径幻觉写 ~/小雷版agent 查空), 下一轮 system 再拍一次真实地图, 就地纠正。
        import os as _os

        _cwd_map = _build_project_map(_os.getcwd())
        system_content += (
            f"\n<project_root>{_cwd_map['root']}</project_root>\n"
            f"<project_map>\n{_cwd_map['map']}\n</project_map>\n"
            "(路径 MUST 写绝对路径：仓库内的文件用真实仓库根 "
            f"{_cwd_map['root']}/...；任务或用户明确指定 ~/... 的路径"
            "（如 ~/Desktop/a/b.md）按家目录原样展开成 /Users/<你>/Desktop/a/b.md，"
            "不要改写成仓库根下的路径，也不要丢掉中间的目录部分)"
        )

        # 注入可用技能元数据（OpenCode 渐进披露：只放描述，LLM 按需 skill 工具加载全文）
        # 2026-10-11 纠偏(用户): 不做"命中关键词自动注入全文"——仍是 agent 自己用
        # skill 工具主动查方法论, 但系统提示词(base.txt Working style "动手前先查 skill")
        # 强制它大任务前先扫 <available_skills> 清单。此处只保证清单一定注入,
        # 并在首调失败/上下文紧张时把清单显式提醒, 不替它塞全文。
        try:
            from core.multi_agent_v2.skills.skill_loader import get_skill_metadata

            _skills_xml = get_skill_metadata()
            if _skills_xml:
                system_content += f"\n\n{_skills_xml}"
        except Exception as _e:
            logger.debug(f"skill 元数据注入失败: {_e}")

        # 注入 MCP 在册表 vs 热展开差异块 (方案A 后半段: 差异交 LLM 自解)
        # 隐患1/3 修: 差异块每个任务只注入一次 (对齐 forced_instructions 的 _fi_consumed 语义),
        # 不再每轮重复塞 — 同一差异反复注入会白吃 token + 让 LLM 反复惦记已处理项。
        if not getattr(ctx, "_mismatch_injected", False):
            try:
                from core.multi_agent_v2.tools.tool_registry import get_tool_registry

                _mismatch_block = get_tool_registry().render_mcp_mismatch_block()
                if _mismatch_block:
                    system_content += f"\n\n{_mismatch_block}"
                    ctx._mismatch_injected = True
            except Exception as _e:
                logger.debug(f"MCP 差异块注入失败: {_e}")

        # 注入强制指令（如：文件写入失败需要重试）
        if ctx.forced_instructions:
            system_content += f"\n\n<forced_instructions>\n{ctx.forced_instructions}\n</forced_instructions>"
            ctx._fi_consumed = True

        # 注入"已执行事实摘要" (P3, 2026-10-20): 与上下文压缩解耦 —
        # 即使 L1a/滑动窗口把旧工具结果抹掉, LLM 仍知道"查过什么 / 全文在哪"。
        try:
            _done_block = _render_done_tools(ctx)
            if _done_block:
                system_content += f"\n\n{_done_block}"
        except Exception:
            pass

        # 注入 agent 自报进度（update_goal progress，跨轮连续性）
        _goal_note = getattr(ctx, "_goal_progress_note", "")
        if _goal_note:
            system_content += f"\n\n<goal_progress>\n{_goal_note}\n</goal_progress>"

        # 修复(C): 每轮强制钉住"当前任务目标"——防止 LLM 中途看到无关数据(如已有报告)
        # 就跑偏去读别的文件/整理目录。把原始 task_description 作为明确锚点注入系统提示，
        # LLM 每轮都清楚自己在完成什么任务、下一步该往哪走。
        # P0-2B: 优先用独立 goal_anchor（spawn 传入的 task_description 原文），
        # 即使 ctx.task_description 被压缩/改写也不丢目标。
        # W4c (2026-10-11): 仅第 0 轮注入任务全文, 后续轮换"进展摘要 + 未做项",
        # 不再每轮复述原文 (治"错拼写/超长清单每轮强化" + 省 context)。
        # 目标锚点不丢: 后续轮仍注 goal_anchor 前 200 字 + TaskProgress 进展。
        try:
            _goal_pin = (
                getattr(ctx, "_goal_anchor", "") or ctx.task_description or ""
            ).strip()
            if _goal_pin:
                if ctx.react_depth == 0:
                    # 第 0 轮: 注入完整任务目标 (截 1600, 清单类任务覆盖全部工作项)
                    _goal_pin_short = _goal_pin[:1600]
                    system_content += (
                        f"\n\n<task_goal>\n"
                        f"【当前任务目标】{_goal_pin_short}\n"
                        f"{get_builder().load('system/goal_discipline').rstrip(chr(10))}\n"
                        f"</task_goal>\n"
                    )
                else:
                    # W4c: 后续轮 — 不复述原文, 只钉"目标前 200 字 + 已完成进展 + 未做项"。
                    # 治: 每轮复述任务原文 (1) 强化错拼写 (2) 清单类任务每轮吃 1600 字 context。
                    _goal_short = _goal_pin[:200]
                    _progress_lines = []
                    try:
                        _tp = getattr(ctx, "task_progress", None)
                        if (
                            _tp
                            and hasattr(_tp, "completed_capabilities")
                            and _tp.completed_capabilities
                        ):
                            for _cap in _tp.completed_capabilities[:8]:
                                _kind = getattr(_cap, "kind", "")
                                _meta = getattr(_cap, "metadata", {}) or {}
                                _desc = (
                                    _meta.get("description")
                                    or _meta.get("path")
                                    or _meta.get("query")
                                    or ""
                                )
                                _progress_lines.append(f"- {_kind}: {str(_desc)[:80]}")
                    except Exception:
                        pass
                    _progress_block = (
                        "\n".join(_progress_lines)
                        if _progress_lines
                        else "(尚未完成实质步骤)"
                    )
                    system_content += (
                        f"\n\n<task_goal_continued>\n"
                        f"【任务目标 (前 200 字)】{_goal_short}\n"
                        f"【已完成进展】\n{_progress_block}\n"
                        f"【纪律】围绕目标推进, 勿跑偏读无关内容。核心交付物(报告/文件/答案)才是终点。\n"
                        f"</task_goal_continued>\n"
                    )
        except Exception:
            pass

        # P1-A (2026-10-05 refactor-agent-simplification): 原 <产物清单> 块（扫描
        # conversation_history 提取 write_file/edit_file 路径）与下方 <progress> 块的
        # "已写入: ..." 信息重复（两者都在告诉 LLM 写过什么文件），且 regex 提取
        # 不稳定（靠中文文案"写入/生成/保存到"匹配）。删除，保留 <progress> 作为
        # 唯一来源（从 TaskProgress capabilities 取，更可靠）。
        except Exception:
            pass

        # 注入警告信息（如：循环检测警告）
        if ctx.warnings:
            warnings_text = "\n".join(ctx.warnings)
            system_content += f"\n\n<warnings>\n{warnings_text}\n</warnings>"
            ctx.warnings.clear()  # 用完清除

        if ctx.personality_prompt:
            system_content = f"{ctx.personality_prompt}\n\n{system_content}"

        # 用户消息：任务描述 + 记忆上下文 + 动态状态（与 system 分离，防截断影响角色定义）
        _user_content = ctx.task_description

        if ctx.knowledge_context:
            _user_content += f"\n\n── 上下文 ──\n{ctx.knowledge_context}\n──"

        # 动态上下文（执行状态 + 失败历史 + 全局进展）
        from datetime import datetime

        current_date = datetime.now().strftime("%Y-%m-%d, %A")
        _user_content += f"\n\n<current_date>{current_date}</current_date>"

        # 全局进展摘要
        _tp = getattr(ctx, "task_progress", None)
        if _tp and _tp.completed_capabilities:
            _written_files = [
                c.metadata.get("path", "")
                for c in _tp.completed_capabilities
                if c.kind == "file_written"
            ]
            _read_files = [
                c.metadata.get("path", "")
                for c in _tp.completed_capabilities
                if c.kind == "file_read"
            ]
            _shell_cmds = [
                c.metadata.get("command", "")[:50]
                for c in _tp.completed_capabilities
                if c.kind == "code_executed"
            ]
            _search_queries = [
                c.metadata.get("query", "")
                for c in _tp.completed_capabilities
                if c.kind == "web_search"
            ]

            _progress_parts = []
            if _written_files:
                _progress_parts.append(
                    f"已写入: {', '.join(set(_written_files))[:100]}"
                )
            if _read_files:
                _unique_read = list(dict.fromkeys(_read_files))[:10]
                _progress_parts.append(
                    f"已读取: {len(_unique_read)} 个文件: {', '.join(_unique_read)}"
                )
            if _shell_cmds:
                _progress_parts.append(f"已执行: {len(_shell_cmds)} 次命令")
            if _search_queries:
                _progress_parts.append(f"已搜索: {len(_search_queries)} 次")

            if _progress_parts:
                _user_content += (
                    f"\n\n<progress>当前进展:\n"
                    + "\n".join(_progress_parts)
                    + "\n</progress>"
                )
            # 显式列出已读文件，防止重复读取
            if _read_files:
                _unique_read = list(dict.fromkeys(_read_files))[
                    :10
                ]  # 去重，保留最近 10 个
                _user_content += (
                    f"\n\n<already_read>你已读取过以下文件，不要再重复读取：\n"
                )
                for _rf in _unique_read:
                    _user_content += f"- {_rf}\n"
                _user_content += "</already_read>"

        if ctx.tool_results:
            total = len(ctx.tool_results)
            success = sum(1 for r in ctx.tool_results if r.get("success"))
            fail = total - success
            tools_used = list(
                set(r.get("tool_call", {}).get("name", "") for r in ctx.tool_results)
            )
            _user_content += f"\n<execution_status>总计{total}轮: {success}成功/{fail}失败, 使用工具: {', '.join(tools_used[:5])}</execution_status>"
        failed = getattr(ctx, "_failed_approaches", None)
        if failed:
            _user_content += "\n<failed_approaches>\n以下方案已经失败，不要重复尝试:"
            for fa in failed[-5:]:
                name = fa.get("tool", "?")
                args_summary = fa.get("args_summary", "")
                err = fa.get("error", "")[:100]
                _user_content += f"\n- {name}({args_summary}): {err}"
            _user_content += "\n</failed_approaches>"

        # ponytail: forced_instructions 也在 user message 前注入（LLM 更难忽略）
        if ctx.forced_instructions:
            _user_content = f"<forced_instructions>\n{ctx.forced_instructions}\n</forced_instructions>\n\n{_user_content}"

        ctx._pending_messages = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": _user_content},
        ]

        # ── 2. 构建 LLM 消息（含对话历史 + RAG 增强 + 个性化）──
        # 2026-11-01: 顺序改为 system → 当前 user（内嵌 <之前的对话>）→ 本轮流水。
        # 旧序 `[system, user] + history` 让历史尾巴（常是"任务已完成，请调用
        # update_goal 结束"这种给模型的指令）成为模型最后读到的内容 → 新任务被吞。
        # 历史只回放**本轮**流水；跨回合历史已压成 ctx._prior_turn_block 放在
        # 当前任务前面（turn_context.py，CLI 同款护栏）。
        _turn_msgs: list = []

        # 注入对话历史（滑动窗口：最近 16 条全量，旧消息 LLM 摘要）
        # 注: conversation_history 只保留工作上下文（摘要/减法的对象）；
        # "用户之前说过什么"以 conversation_ledger 账本为准, 需要时 search_history 翻。
        _turn_hist: list = []
        if ctx._conversation_history:
            try:
                from .turn_context import split_turn_history

                _, _turn_hist = split_turn_history(
                    ctx._conversation_history,
                    int(getattr(ctx, "_turn_history_start", 0) or 0),
                )
            except Exception:  # noqa: BLE001
                _turn_hist = list(ctx._conversation_history)
        if _turn_hist:
            _MAX_WINDOW = 16
            _hist = _turn_hist
            if len(_hist) > _MAX_WINDOW:
                _recent = _hist[-_MAX_WINDOW:]
                _old = _hist[:-_MAX_WINDOW]
                # 用 LLM 压缩旧消息为结构化摘要
                # 2026-10-21: 旧实现**每次 LLM 调用**都把同一批旧消息重新摘要一遍
                # （历史每步 +2 条 → 从第 9 步起几乎每步都触发），而
                # `_summarize_history` 的 LLM 超时写死 8s < Agnes 实测 14s 中位延迟
                # → **每步白烧 8s + 一次请求**，永远只拿到降级文本
                # （probe_caller.log 11:34:28→11:34:36 正好 8.01s）。
                # 现在按"旧消息条数"缓存，攒够 _HIST_SUMMARY_REFRESH_EVERY 条再重算。
                _summary = await _cached_history_summary(
                    ctx, _old, self._summarize_history
                )
                if _summary:
                    ctx._pending_messages[0][
                        "content"
                    ] += f"\n\n【历史摘要 — 以下 {len(_old)} 条消息已压缩】\n{_summary}"
                _turn_msgs = _recent
            else:
                _turn_msgs = _hist

        messages = _compose_llm_messages(ctx, ctx._pending_messages, _turn_msgs)

        # RAG 检索增强默认关闭（2026-10-23）。
        #
        # 为什么默认关：普通问答/代码/文件分析不需要联网检索，而默认的
        # DuckDuckGo 在受限网络下每次要等满 10s 才超时；更糟的是搜索失败时
        # 下面不会置 `_rag_injected`，后续 LLM 步骤会反复重试（实测“1+1”
        # 被拖到 166s）。RAG 只适合明确需要外部知识库/最新资料的场景。
        #
        # 需要时显式打开：XIAOLEI_ENABLE_RAG=1（1/true/yes/on）。
        # 代码保留不删，方便以后接本地知识库；默认路径不再发起任何联网检索。
        if (
            _rag_enabled()
            and ctx.react_depth == 0
            and not getattr(ctx, "_rag_injected", False)
        ):
            try:
                rag_results = await self._rag_query(ctx.task_description)
                if rag_results:
                    ctx.knowledge_context += f"\n【知识库参考】\n{rag_results}"
                    ctx._rag_injected = True  # 标记已注入，后续轮不再查询
                    # ponytail: RAG → web_search 串行：先用知识库回答，再用联网补充最新信息
                    if _task_flags.get("search"):
                        messages[0][
                            "content"
                        ] += "\n\n【搜索策略】知识库提供了基础信息，但对最新/未收录的内容可能不全。先用知识库回答主体，再用 web_search 补充最新数据和细节。禁止一轮就结束。"
            except Exception:
                pass
        elif (
            _rag_enabled()
            and ctx.react_depth <= 2
            and getattr(ctx, "_rag_injected", False)
        ):
            # 后续轮复用已注入的知识
            messages[0]["content"] += f"\n\n【知识库参考】\n{ctx.knowledge_context}"

        if plan_context:
            messages[0]["content"] += plan_context

        # ── 3. 调用 LLM（最多 2 次，空转自动重试）──
        # 设置父代理状态（子代理生成时自动注入上下文）
        # 压测修复(2026-09-22): 子代理不得覆写主代理的父状态 — 全局 _parent_state
        # 若被子代理改写, 主代理后续 spawn 会拿到"上一个子代理"的上下文(跨代理污染)。
        try:
            if getattr(ctx, "_is_subagent", False):
                pass  # 子代理跳过, 保持主代理的父状态
            else:
                from .subagent.spawn import set_parent_state
            _conv_summary = ""
            if ctx._conversation_history:
                _recent = ctx._conversation_history[-6:]
                _conv_summary = "\n".join(
                    str(m.get("content", m.get("tool_call_id", "")))[:200]
                    for m in _recent
                )
            _tool_summary = ""
            if ctx.tool_results:
                _tool_summary = "\n".join(
                    f"[{r.get('tool_call', {}).get('name', '?')}]: "
                    f"{str(r.get('result', ''))[:200]}"
                    for r in ctx.tool_results[-3:]
                )
            _session_ad = ""
            try:
                from core.memory.session_manager import get_session_manager

                _ad_mgr = get_session_manager()
                _session_ad = _ad_mgr.artifacts_dir or ""
            except Exception:
                pass
            if not getattr(ctx, "_is_subagent", False):
                set_parent_state(
                    task_description=ctx.task_description,
                    conversation_summary=_conv_summary[:2000],
                    tool_results_summary=_tool_summary[:3000],
                    artifacts_dir=_session_ad,
                )
        except Exception:
            pass
        # 硬限制：如果同一文件已读超过 2 次，强制注入终止指令
        if getattr(ctx, "_read_file_paths", {}):
            _repeat_reads = [(p, c) for p, c in ctx._read_file_paths.items() if c > 2]
            if _repeat_reads:
                _file_list = ", ".join(p.split("/")[-1] for p, c in _repeat_reads[:3])
                # P1: 重复读文件 >2 次 → 事后诊断，不再每轮硬逼"🚨紧急终止"。
                # 反复读同文件说明模型在原地打转，但"紧急终止 + 禁止再读"是强打断；
                # 对齐 OpenCode checkpoint 引导：只标记一次（_repeat_read_warned），
                # 让模型看到"已重复读取 X"的提示自行换方向，不靠 forced_instructions 按头停手。
                if not getattr(ctx, "_repeat_read_warned", False):
                    ctx._repeat_read_warned = True
                    logger.info(f"重复读文件预警（仅诊断，不强制注入）: {_file_list}")
        # ponytail: LLM 会在回复中输出 thinking 文本 + tool_calls，由 system prompt 引导
        _last_reply = ""
        _plain = ""  # 2026-11-07: 纯文本轮 unpack 后的正文 (循环前初始化, 防 413 等 continue 路径落到轮末记账时 NameError)
        _round_idle = True
        _has_successful_results = bool(
            ctx.tool_results and any(r.get("success") for r in ctx.tool_results)
        )
        for _attempt in range(2):
            # 2026-10-23: 并行工具调用/历史压缩可能留下“assistant(tool_calls)
            # 后夹着 user 观察”的非法序列 → DeepSeek 400。发请求前统一重排。
            messages = _repair_tool_call_history(messages)
            # W1: 首调卡死标记每个 attempt 重置 — except 块引用它判"是否本次首调超时",
            # 防御性先置 False, 避免首调前的 await(如 spinner 入口)提前超时致 NameError。
            _subagent_first_call_stall = False
            try:
                # 修 1 (2026-10-11): 子代理冷启动活动戳 — LLM 调用发出即刷新，
                # 让轮末 idle 看门狗从第 0 轮起就能区分"在等 LLM/429"与"真卡死"。
                # 此前 ctx._last_activity_ts 只在 run_react 入口 (L2347) 初始化，
                # 轮末兜底 getattr(ctx,'_last_activity_ts',time.monotonic()) 每次现取当前时刻
                # → 第 0 轮 _idle_for 恒≈0，idle 看门狗全程无效，只有 W1 首调 60s stall 兜底。
                if getattr(ctx, "_is_subagent", False):
                    # 2026-10-22 定位用: mini5 出现"子代理启动 → 首次 LLM 返回"之间
                    # 10 分钟**零日志**黑洞 (prompt_tokens 只有 2286, 说明不是长上下文),
                    # 在第一枪发出前打点, 把"准备阶段"和"等 provider"分开。
                    # 注意: 必须排在刷活动戳**之前** —— 下面这两行是
                    # `test_regress_subagent_cold_start_fixes` 的相邻性守卫。
                    if not getattr(ctx, "_first_llm_logged", False):
                        ctx._first_llm_logged = True
                        logger.info(
                            "Subagent [%s] 首次 LLM 调用发出 (react 内已用 %.1fs, "
                            "messages=%d, tools=%d)",
                            getattr(ctx, "session_id", "?"),
                            time.time()
                            - float(getattr(ctx, "_react_started_at", time.time())),
                            len(messages or []),
                            len(ctx.tool_defs or []),
                        )
                    _touch_agent_activity(ctx)
                # P2-5: 按模型能力自动降级调整参数（temperature / max_tokens）
                from core.engine.llm_backend import adjust_params_for_model

                _model_name = getattr(router, "get_model", lambda: None)() or ""
                # P0-7 遗留修 (11-30 真机): 本轮实际模型名先落 ctx.last_model ——
                # last_usage.model 只有上游带 usage 字段才回填, 不带 usage 的后端
                # (agnes-flash 等) 会让 thinking 表/讫行 model 列常空。
                ctx.last_model = _model_name
                _adj_temp, _adj_max_tok = adjust_params_for_model(
                    _model_name, temperature=0.7, max_tokens=32768
                )
                task = asyncio.create_task(
                    router.chat_stream_compat(
                        messages,
                        temperature=_adj_temp,
                        max_tokens=_adj_max_tok,
                        tools=ctx.tool_defs if ctx.tool_defs else None,
                    )
                )
                try:
                    from core.ui.spinner import shimmer_spinner

                    async with shimmer_spinner("Thinking…") as _shimmer:
                        # T1: 超时时值与后端层共享单一来源 (config llm.timeout × 思考模型系数),
                        # 消除 120/180 两层不一致导致的孤儿请求 (外层先弃、内层继续烧配额)
                        # T3: 第 2 次 attempt 超时减半 — 第 1 次已等满, 重复等待无意义
                        from core.engine.llm_backend import default_call_timeout

                        _llm_timeout = default_call_timeout() / (2**_attempt)

                        # W1 (2026-10-08): 子代理未起步时收紧首调超时 — 治 "300s 白烧" 死法。
                        # 正常 run_react 外层有 _SUBAGENT_TIMEOUT 兜底, 但单 LLM 调用
                        # 卡死时 (轮末 idle 看门狗只在轮末跑, 轮 0 首调管不到) 白烧至外层硬超时。
                        # A (2026-10-20 语义变更): 首调不再固定 60s — 改自适应预算
                        # _subagent_first_call_budget() = clamp(120s + 15s×在飞数 +
                        # 2.5×近3次中位数, 120, 180)。原因: 实测 Agnes 4 并发时 TTFT 68-69s,
                        # 固定 60s 把"排队慢"当"死了"(deerflow 事故 4 子代理全灭)。
                        # 仍只在"未起步(无成功工具调用) + 首调"时生效; 已起步子代理保持
                        # 正常 180s/90s 预算。
                        # 修 2 (2026-10-11): 429 退避期豁免 — 全局 429 冷却窗口还剩 N 秒没退避完时，
                        # 预算再叠加 min(N, 60s) 并封顶 cap，退避期不算"无活动"。
                        # 429 退避在 llm_backend._429_sleep 内阻塞，被 wait_for 包着一起倒计时，
                        # 不改这里 → 退避中就被误杀成"在等 429"。
                        _subagent_first_call_stall = (
                            getattr(ctx, "_is_subagent", False)
                            and not _has_successful_results
                            and _attempt == 0
                        )
                        if _subagent_first_call_stall:
                            # A (2026-10-20): 自适应预算, 不再固定 60s —
                            # 实测 Agnes 4 并发时 TTFT 68-69s, 固定值会把"活着的慢"判死。
                            _llm_timeout = _subagent_first_call_budget()
                            try:
                                from core.engine.llm_backend import (
                                    global_429_cooldown_until,
                                )

                                _429_remaining = max(
                                    0.0, global_429_cooldown_until() - time.time()
                                )
                                if _429_remaining > 0:
                                    # 429 冷却期不算"无活动", 在预算上叠加 (仍封顶)
                                    _llm_timeout = min(
                                        _llm_timeout + min(_429_remaining, 60.0),
                                        _subagent_first_call_cap(),
                                    )
                            except Exception:
                                pass
                        # 在飞计数 + 成功延迟采样 (供下一批首调自适应)
                        # P0 (2026-10-27 治根): TTFT 心跳保活 — 非流式路径 (Agnes force_non_stream)
                        # 没有流式看门狗, 只能靠 wait_for 总超时墙 (180s) 判死活。
                        # 实测 Agnes 4 并发 TTFT 68-69s + 思考模型 30-60s 生成, 合计 90-150s 仍正常,
                        # 但 180s 墙把"排队慢/思考慢"误判成"死了" (2026-10-27 /orchestrate 事故:
                        # 15:18 后 Agnes 402 欠费 + 429 全挂, 子代理首调 185.8s 无响应撞墙崩溃)。
                        # 改法: 前 TTFT 预算内 task 没返回 → 取消 + 立即重试 (不消耗 attempt 预算);
                        # 第二次重试仍无响应 → 走原有 _llm_timeout 总墙。
                        # P0.5 (2026-10-27 实测修正): 默认 TTFT = 总墙 - 30s (而非固定 60s),
                        # 让"慢但活着"(95s 在 180s 墙内)自然通过不触发取消, 只有"总墙内
                        # 30s 仍无响应"(真死)才触发取消 + 重试 — 避免 95s 慢调用被 60s
                        # 阈值误取消 (16:30 实测 95s 调用被 60s TTFT 误判, 拖慢到 298.7s)。
                        # P0.5 默认: TTFT = 总墙 - 30s (env XIAOLEI_LLM_TTFT_BUDGET 可显式覆盖;
                        # 设 0 = 关 TTFT 心跳走总墙回滚)。总墙 180s → 默认 TTFT 150s,
                        # 95s 慢调用在 150s 内自然返回不触发取消; 只有"150s 无响应 + 剩余
                        # 30s 仍无响应 = 总墙 180s"才判死。既治"真死白等 180s"(快暴露),
                        # 又不误杀"95s 慢但活着"(自然通过)。
                        _ttft_budget = float(
                            os.environ.get(
                                "XIAOLEI_LLM_TTFT_BUDGET",
                                str(max(_llm_timeout - 30, 30)),
                            )
                        )
                        _call_started = time.monotonic()
                        _LLM_INFLIGHT += 1
                        _call_ok = False
                        _ttft_retry_done = False
                        try:
                            if _ttft_budget > 0:
                                # 阶段 1: TTFT 心跳 — 前 30s 无响应就取消 + 重试 (不计入 attempt)
                                try:
                                    reply = await asyncio.wait_for(
                                        task, timeout=_ttft_budget
                                    )
                                    _call_ok = True
                                except asyncio.TimeoutError:
                                    # TTFT 心跳触发 → 取消本次, 立即重试 (不消耗 attempt 预算)
                                    task.cancel()
                                    try:
                                        await task
                                    except asyncio.CancelledError:
                                        pass
                                    _ttft_retry_done = True
                                    logger.info(
                                        "TTFT 心跳触发: LLM %.0fs 无响应 → 取消重试 (attempt=%d, 不消耗预算)",
                                        _ttft_budget,
                                        _attempt,
                                    )
                                    # P2-5: TTFT 重试路径也应用模型能力参数调整
                                    _adj_temp_r, _adj_max_tok_r = (
                                        adjust_params_for_model(
                                            _model_name,
                                            temperature=0.7,
                                            max_tokens=32768,
                                        )
                                    )
                                    _new_task = asyncio.create_task(
                                        router.chat_stream_compat(
                                            messages,
                                            temperature=_adj_temp_r,
                                            max_tokens=_adj_max_tok_r,
                                            tools=(
                                                ctx.tool_defs if ctx.tool_defs else None
                                            ),
                                        )
                                    )
                                    task = _new_task
                                    try:
                                        # 阶段 2: 重试后用剩余的总预算 (避免两次 TTFT 都
                                        # 只给 30s, 把"思考模型 90s 正常"误判成超时)
                                        _retry_budget = max(
                                            _llm_timeout - _ttft_budget, 0
                                        )
                                        reply = await asyncio.wait_for(
                                            task, timeout=_retry_budget
                                        )
                                        _call_ok = True
                                    except asyncio.TimeoutError:
                                        raise  # 让外层 except asyncio.TimeoutError 处理
                            else:
                                # TTFT 心跳关闭 (env=0) → 直接走总超时墙 (回滚路径)
                                reply = await asyncio.wait_for(
                                    task, timeout=_llm_timeout
                                )
                                _call_ok = True
                        finally:
                            _LLM_INFLIGHT = max(0, _LLM_INFLIGHT - 1)
                            if _call_ok:
                                try:
                                    _LLM_LATENCY.append(
                                        time.monotonic() - _call_started
                                    )
                                except Exception:
                                    pass
                except asyncio.TimeoutError:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    raise
                except Exception as _inner_e:
                    _err_str = str(_inner_e).lower()
                    # 2026-12-20 对标 OpenCode provider-error: is_context_overflow 措辞表
                    # (40+ 跨厂商 + 中文「Prompt 超长」) 覆盖旧 is_payload_too_long 5 词,
                    # 并加 429 结构化短路 (429 正文撞「too many tokens」不判溢出)。
                    # 旧 is_payload_too_long 保留在 OR 里 — 向后兼容 413 位点语义。
                    if is_payload_too_long(_inner_e, _err_str) or is_context_overflow(_inner_e, _err_str):
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
                        # V1 ReactCompact: aggressive on-the-fly compaction
                        # P1: 接同一 85% 窗口判断 — 滑窗裁剪够则 0 LLM, 不够才升级
                        _budget = getattr(ctx, "context_budget", None)
                        if _budget is not None and not _budget._over_compact_trigger(
                            ctx
                        ):
                            # 未超 85% 窗口: 413 不是窗口问题 (可能是 prompt 单条超长),
                            # 仅跑 V1 8-layer (无 LLM), 不烧 LLM 摘要
                            from core.memory.context_compactor import get_compactor

                            _compactor = get_compactor()
                            if ctx._conversation_history:
                                ctx._conversation_history = _compactor.handle_api_error(
                                    ctx._conversation_history, _inner_e
                                )
                                # 2026-11-01: 压缩后列表可能被重写, 界失效 → 整体当本轮
                                ctx._turn_history_start = 0
                                messages = _compose_llm_messages(
                                    ctx, ctx._pending_messages, _turn_only_history(ctx)
                                )
                                logger.debug(
                                    "V1 ReactCompact (non-85%) triggered for 413, no LLM"
                                )
                                continue
                        # 超 85% 窗口: 滑窗裁剪 + LLM 摘要兜底 (统一 85% 触发线)
                        if _budget is not None:
                            await _budget.async_check_and_compact(ctx)
                            ctx._turn_history_start = 0
                        else:
                            from core.memory.context_compactor import get_compactor

                            _compactor = get_compactor()
                            if ctx._conversation_history:
                                ctx._conversation_history = _compactor.handle_api_error(
                                    ctx._conversation_history, _inner_e
                                )
                                ctx._turn_history_start = 0
                            messages = _compose_llm_messages(
                                ctx, ctx._pending_messages, _turn_only_history(ctx)
                            )
                        logger.debug(
                            "V1 ReactCompact (85% over) triggered for 413, retrying"
                        )
                        continue
                    if not task.done():
                        task.cancel()
                    raise
                reply = str(reply) if reply else ""
                # P3 (2026-10-18 体检): 存本轮 LLM usage → ctx.last_usage，
                # _ledger_log_final_answer 收尾时据此把 input/output tokens 落 SQLite。
                # reply 是 chat_stream_compat 的 OpenAI 风格 JSON，usage best-effort：
                # 上游不带 usage 字段则不覆盖旧值，不设 0。
                try:
                    if reply.startswith("{"):
                        _usage_parsed = safe_parse_json(reply)
                        _u = (
                            _usage_parsed.get("usage")
                            if isinstance(_usage_parsed, dict)
                            else None
                        )
                        if isinstance(_u, dict):
                            ctx.last_usage = {
                                "prompt_tokens": int(_u.get("prompt_tokens") or 0),
                                "completion_tokens": int(
                                    _u.get("completion_tokens") or 0
                                ),
                                "model": str(_usage_parsed.get("model", "") or ""),
                            }
                except Exception:
                    pass
                is_truncated = (
                    getattr(reply, "truncated", False)
                    if hasattr(reply, "truncated")
                    else False
                )
                if getattr(ctx, "_is_subagent", False):
                    _touch_agent_activity(
                        ctx
                    )  # 子代理空闲看门狗: LLM 成功回复刷新活动戳

                # 防御：空响应视为 LLM 失败（如速率限制、超时、截断等）
                # 2026-11-13 (用户现场「跑到后面就不动了」): 旧代码写 `not tool_calls`,
                # 而此作用域/模块都**没有** tool_calls 这个名字 → 每次 LLM 返回空串
                # (429 风暴/超时后常见) 就抛 NameError, 被外层 `except Exception` 吞成
                # `llm_error: name 'tool_calls' is not defined` 直接中断本轮 ——
                # 本该优雅走 llm_empty_response 的路径变成死得莫名其妙。
                if not reply and not getattr(reply, "tool_calls", None):
                    logger.warning(f"LLM 第{ctx.react_depth}轮返回空响应，中断执行")
                    ctx.last_error = "LLM 返回空响应"
                    ctx.exit_reason = "llm_empty_response"
                    ctx.interrupted = True
                    return

                # 2026-10-19 修复 (预存缺陷): LLM 全后端不可用时, 后端返回
                # "[LLM_MOCK] 系统正在处理您的请求..." 的占位响应 (is_mock=True)。
                # 旧行为把它当**正常回答**继续走: 送进 safe_parse_json 反复刷
                # "JSON 修复失败: [LLM_MOCK]...", 甚至可能被当 final_answer 交给用户。
                # 现在识别为"服务暂不可用"的结构化失败, 立刻收尾并给出可操作提示。
                if _is_mock_reply(reply):
                    logger.warning(
                        f"LLM 第{ctx.react_depth}轮为兜底占位响应 (后端全不可用)"
                    )
                    # 2026-10-20 对标 OpenCode model-retry.ts: 后端全不可用不再"一次就判死",
                    # 先有界退避重试 (_await_llm_recovery, 默认 3 次 5/10/20s, env 可调),
                    # 等到了真实回复就继续本轮 (用户可见 "⏳ LLM 暂不可用, 等待后重试")。
                    _recovered = await _await_llm_recovery(router, messages, ctx)
                    if _recovered:
                        logger.warning(
                            f"LLM 第{ctx.react_depth}轮退避重试成功, 继续执行"
                        )
                        reply = _recovered
                        is_truncated = False
                    else:
                        _unavailable_msg = (
                            "LLM 服务暂不可用（所有后端均失败：限流/欠费/超时）。"
                            "本轮未获得真实回复，请稍后重试；未完成的任务可用 -c 续接。"
                        )
                        if getattr(ctx, "_is_subagent", False):
                            # 2026-10-20: 子代理不再当作"任务死" — 结构化挂起语义,
                            # spawn.py 据此落 _llm_suspended partial + state=interrupted,
                            # 主代理可 wait_agent / 重派 / -c 续接 (对齐 OpenCode 可恢复中断)。
                            ctx.last_error = (
                                _unavailable_msg
                                + " 子代理已挂起（llm_unavailable_suspended），"
                                "LLM 恢复后可续接或重派。"
                            )
                            ctx.exit_reason = "llm_unavailable_suspended"
                            ctx._llm_suspended = {
                                "rounds_done": ctx.react_depth,
                                "reason": "llm_unavailable",
                                "resumable": True,
                            }
                        else:
                            ctx.last_error = _unavailable_msg
                            ctx.exit_reason = "llm_error"
                        logger.warning(
                            f"LLM 第{ctx.react_depth}轮退避重试耗尽 "
                            f"(exit_reason={ctx.exit_reason}), 中断执行"
                        )
                        ctx.interrupted = True
                        return

                logger.debug(
                    f"LLM第{ctx.react_depth}轮回复({len(reply)}字符) truncated={is_truncated}"
                )
                _ctx_text = (
                    _safe_extract(reply, fallback=reply[:200])
                    if reply.startswith("{")
                    else reply
                )
                ctx.knowledge_context += (
                    f"\nLLM第{ctx.react_depth}轮: {_ctx_text[:300]}"
                )
                # P3 (2026-10-18 体检): 提取 reasoning 思考链存 ctx, 收尾落
                # artifacts/reasoning.md (治"为什么这么做"翻旧账看不到)。
                # reply 的 JSON 由 chat_stream_compat 序列化, 含 reasoning_content。
                _reasoning = _extract_reasoning_from_reply(reply)
                if _reasoning:
                    if not hasattr(ctx, "_reasoning_parts"):
                        ctx._reasoning_parts = []
                    ctx._reasoning_parts.append(_reasoning[:2000])

                # P0-7 (2026-11-30): 逐轮思考落盘 (DB thinking 表 + 账本 + artifact)。
                # 思考型模型取 reasoning_content, 普通模型取 assistant 可见文本;
                # mock 回复不落 (假回复不是思考); 纯 JSON 工具调用回复 (无文本)
                # 也不落 (原始 JSON dump 不是思考)。门控/永不抛在 _thinking_persist。
                _thinking_text = _reasoning or _ctx_text
                if (_thinking_text
                        and not str(_thinking_text).startswith("{")
                        and not getattr(reply, "is_mock", False)
                        and not str(reply).startswith("[LLM_MOCK]")):
                    _thinking_persist(ctx, _thinking_text)

                # 解析工具调用
                tool_calls = parse_tool_calls(reply)
                # 防御：模型可能返回 function 为非 dict（如字符串），导致下方
                # 过滤器 .get("function", {}).get("name") 报 'str' object has no attribute 'get'。
                for _tc in tool_calls:
                    if isinstance(_tc, dict) and not isinstance(_tc.get("function"), dict):
                        _tc["function"] = {}
                # ponytail: 截断且无tool_calls → 注指令重试。
                # 真实测试（象棋）：600 字总结末尾戛然而止（"规则校验：不能"）——
                # 原条件 len<50 只拦极短截断，长总结截断直接当 final_answer 泄漏给用户。
                # 改为：任何被标记 truncated 的纯文本回复都触发一次续写重试（_attempt<1 防死循环）
                if is_truncated and not tool_calls and _attempt < 1:
                    ctx.forced_instructions = (
                        "你的上次回复被截断（输出token不够）。请简洁回答，"
                        "只输出最关键的结论或直接调用工具。不要输出冗长的前言或解释。"
                    )
                    logger.debug(f"第{ctx.react_depth}轮输出截断，注指令重试")
                    # 重建消息重试
                    # 2026-11-01: 走统一组装器 —— 历史**不能**排在当前任务之后,
                    # 否则 sessions/<sid>.json 尾巴的"任务已完成, 请调 update_goal"
                    # 会成为模型最后读到的指令（网页现场）。这里只临时给 system
                    # 追加局部 retry_hint，不污染 _pending_messages / 全局 forced_instructions。
                    _retry_sys = ctx._pending_messages[0]["content"]
                    _retry_sys += (
                        "\n\n<retry_hint>上次回复因输出 token 截断未完整，"
                        "请简洁回答，只给最关键结论或直接调工具。</retry_hint>"
                    )
                    messages = _compose_llm_messages(
                        ctx,
                        [
                            {"role": "system", "content": _retry_sys},
                            {"role": "user", "content": ctx.task_description},
                        ],
                        _turn_only_history(ctx),
                    )
                    continue

                # 过滤：从 tool_defs 里排除掉的工具，解析出来的也不应该执行
                if tool_calls and ctx.tool_defs:
                    valid_names = {
                        t.get("function", {}).get("name", "") for t in ctx.tool_defs
                    }
                    _dropped = [
                        tc.get("function", {}).get("name", "?")
                        for tc in tool_calls
                        if tc.get("function", {}).get("name", "") not in valid_names
                    ]
                    if _dropped and not getattr(ctx, "_fi_consumed", False):
                        # ponytail: 丢弃必须反馈 — 真实测试：fetch_url 被 _data_fetched 隐藏后，
                        # LLM 惯性再调 → 调用凭空蒸发零反馈 → agent 困惑空转 8 轮
                        _dropped_str = ", ".join(_dropped)
                        # P1: 纯过程类 nudge → 改为事后诊断，不再强制 write_file / update_goal
                        # 信息性反馈（工具被隐藏）保留，过程类指令转为日志 + 系统观察
                        logger.info(
                            f"[P1 诊断] 工具 {_dropped_str} 已被系统隐藏（数据已获取足够），"
                            f"已从本轮调用中移除，模型自行决定后续动作"
                        )
                        # 2026-11-29 修（ARC 重测 16 题现场 llm_error 强停）: 原代码 append
                        # 到局部 _deferred_tool_messages — 该局部只在兄弟方法
                        # on_tool_invoke 里存在 → 本方法内引用必 NameError → 整轮按
                        # 「LLM 调用失败」终止。改走跨方法通道: 入 ctx 队列, 由
                        # on_tool_invoke 开头排空合并, 仍追加在整批 tool 消息之后
                        # （保持 assistant(tool_calls)/tool 响应连续, OpenAI 协议）。
                        _p1_obs = (
                            f"【系统观察】你调用的 {_dropped_str} 已被系统隐藏（数据已获取足够，不再需要）。"
                            f"本轮已自动移除这些调用，请基于已有数据继续，自行决定是否写交付物或调用其他工具。"
                        )
                        if not getattr(ctx, "_deferred_tool_messages", None):
                            ctx._deferred_tool_messages = []
                        if not any(
                            m.get("content") == _p1_obs
                            for m in ctx._deferred_tool_messages
                        ):
                            ctx._deferred_tool_messages.append(
                                {"role": "user", "content": _p1_obs}
                            )
                    tool_calls = [
                        tc
                        for tc in tool_calls
                        if tc.get("function", {}).get("name", "") in valid_names
                    ]

                if tool_calls:
                    ctx._pending_tool_calls = tool_calls
                    ctx._pending_reply = reply
                    ctx.consecutive_idle_rounds = 0  # 有工具调用，重置空转计数
                    _round_idle = False
                    break  # 有工具调用 → 跳出重试循环

                # 轮末拒收 (2026-12-14 现场 b96676a9): 退化工具调用 XML 记号不许被
                # 当「完整答复」收下。成形 XML 调用已在尝试5解析进 tool_calls (走了上面
                # 的 break); 走到这里说明记号没解析出可执行调用 (名字不在工具表 / 退化
                # 无名字)。有界催改: 预算内 → 带纠正指令重发 LLM; 用尽 → 放行并打标。
                _mk_gate = _tool_markup_gate(ctx, reply, can_retry=(_attempt < 1))
                if _mk_gate == "retry":
                    _mk_sys = ctx._pending_messages[0]["content"]
                    _mk_sys += (
                        "\n\n<retry_hint>你上一条回复写了一段工具调用 XML 记号"
                        "（<function_calls>/<invoke> 等），它没有被解析执行。"
                        "不要再把工具调用写成文本：需要调工具就直接调用工具；"
                        "如果其实是想直接回答用户，请用正常文字作答。</retry_hint>"
                    )
                    messages = _compose_llm_messages(
                        ctx,
                        [
                            {"role": "system", "content": _mk_sys},
                            {"role": "user", "content": ctx.task_description},
                        ],
                        _turn_only_history(ctx),
                    )
                    logger.warning(
                        f"[轮末拒收] 退化工具调用记号未解析出可执行调用, "
                        f"催改 {getattr(ctx, '_tool_markup_nudges', 0)}/"
                        f"{_TOOL_MARKUP_MAX_NUDGES}"
                    )
                    continue

                # 没有工具调用 = 一次完成的轮次（deepseek-harness: no tool calls → completed）
                # 不强制重试；是否续轮由主循环的 goal-round 逻辑决策
                _last_reply = reply
                # ponytail: 从 JSON 响应中提取纯文本
                # P0-1: 原始 JSON chunk（content 空 + 悬空 tool_call）不当地文本/历史传播
                _plain = reply
                if _plain.startswith("{"):
                    _extracted = _extract_text_from_json(_plain)
                    if _extracted and not _is_raw_json_chunk(_extracted):
                        _plain = _extracted
                    else:
                        _plain = (
                            ""  # 悬空 raw chunk → 留空，避免原始 JSON 污染历史/答案
                        )

                _plan_done = ctx.plan and all(s.status == "done" for s in ctx.plan)
                if _plan_done:
                    ctx.final_answer = _plain
                    _ledger_log_module(
                        str(getattr(ctx, "user_id", "") or "") or "default_user",
                        str(getattr(ctx, "_session_id", "") or ""),
                        "assistant",
                        (_plain or "")[:2000],
                        ctx.task_description,
                    )  # 账本: 最终回答落档
                    ctx.interrupted = True
                    ctx.exit_reason = "plan_completed"
                    break
                # 压测修复(2026-09-22 fan-out 数据回传): 子代理短生命周期——
                # 已有成功 write_file/edit_file 交付物后的首个纯文本回复 = 完成声明，
                # 直接收尾（不再等 plan all-done，避免 mock/真实 LLM 都空转到轮次上限，
                # 最终答案退化成兜底词、子代理实抓数据回传主代理断链）。
                # 无交付物的纯文本回复仍走原有空转/续轮逻辑，行为不变。
                elif (
                    getattr(ctx, "_is_subagent", False)
                    and _plain.strip()
                    and not getattr(ctx, "_tool_markup_accepted_unparsed", False)
                ):
                    _sub_has_written = any(
                        r.get("success")
                        and r.get("tool_call", {}).get("name")
                        in ("write_file", "edit_file")
                        for r in (ctx.tool_results or [])
                    )
                    if _sub_has_written:
                        ctx.final_answer = _plain.strip()
                        _ledger_log_module(
                            str(getattr(ctx, "user_id", "") or "") or "default_user",
                            str(getattr(ctx, "_session_id", "") or ""),
                            "assistant",
                            _plain.strip()[:2000],
                            ctx.task_description,
                        )
                        # 2026-11-09 收口（用户拍板，对齐主代理 L7005 修法）: 子代理短
                        # 生命周期出口不再无条件 success。正文设进 final_answer 的当下
                        # 先问验证器证据门：本会话跑了**红**验证器时验证门抢先，直接如实
                        # 收尾（success=False）——子代理把"验证器没绿"报回主代理，由主代理
                        # 决定重派/续接（子代理侧不做 nudge 自修复循环：attempt 循环的 LLM
                        # 调用不复用 gate 的 forced_instructions，nudge 会落空）。
                        #   预算已耗尽 → 门已置 interrupted + exit_reason=verification_*；
                        #   仅注入纠正指令（未耗尽）→ 补置 exit_reason/interrupted。
                        # 绿验证器 / 无验证器 → 门放行，走下方原 success 出口（零行为变化）。
                        _v_block, _v_reason = _verification_evidence_gate(ctx)
                        if _v_block:
                            if not getattr(ctx, "interrupted", False):
                                ctx.exit_reason = _v_reason
                                ctx.last_error = str(_v_reason or "")
                                ctx.interrupted = True
                            break
                        # M8: 该出口不必然再走 _ledger_log_final_answer (react_depth<3 时),
                        # 子代理结论在此直接落 SQLite, 免得最终答复只活在内存里。
                        # 2026-10-23: DB 存全文（账本仍 2000），不再只留截断残片。
                        _sqlite_log_message(
                            ctx,
                            "assistant",
                            _plain.strip(),
                            {
                                "round": ctx.react_depth,
                                "exit": "subagent_deliverable_complete",
                            },
                            require_subagent=True,
                        )
                        ctx.interrupted = True
                        ctx.exit_reason = "subagent_deliverable_complete"
                        break
                # ponytail: 思考文本存入历史，续轮/兜底时可见（durable record）
                if _plain and len(_plain) > 20:
                    ctx._conversation_history.append(
                        {"role": "assistant", "content": _plain[:2000]}
                    )
                    _ledger_log_module(
                        str(getattr(ctx, "user_id", "") or "") or "default_user",
                        str(getattr(ctx, "_session_id", "") or ""),
                        "assistant",
                        _plain[:2000],
                        ctx.task_description,
                    )  # 账本: 思考/回复落档
                    # M8: 子代理每段文本回复即时入 SQLite (append-only) —
                    # 轮末被 idle/超时/崩溃掐断时, 最后一条 assistant 已在表里。
                    # 2026-10-23: DB 存全文（账本 _ledger_log_module 仍传 2000）。
                    _sqlite_log_message(
                        ctx,
                        "assistant",
                        _plain,
                        {"round": ctx.react_depth},
                        require_subagent=True,
                    )
                # 纯文本回复就是本轮结束。原实现没有 break，会继续 for _attempt
                # 的第二次请求，把同一段最终答案再问一遍（DeepSeek 实测每次文本
                # 轮 2 次 LLM 调用；叠加步骤空转后就是 60~70s 才收尾）。
                break
            except asyncio.TimeoutError:
                # W1 (2026-10-08) → B (2026-10-20 语义变更):
                # 旧口径把首调超时打 subagent_first_call_stall → spawn 落 state=error,
                # 等于"等得久 = 失败"。实测这几乎总是 provider 慢/排队 (Agnes 4 并发
                # 68-69s), 子代理本身没做错任何事。
                # 新口径: exit_reason=llm_unavailable_suspended (与 P0 挂起同一套),
                # spawn 落 state=interrupted + _llm_suspended partial → 可重派 / -c 续接。
                # 主代理超时 / 已起步子代理的正常超时仍走 llm_timeout。
                if _subagent_first_call_stall:
                    _budget_s = 0.0
                    try:
                        _budget_s = float(_llm_timeout)
                    except Exception:
                        pass
                    logger.warning(
                        f"W1: 子代理首调 LLM {_budget_s:.0f}s 无响应 "
                        f"(round={ctx.react_depth}, 在飞={_LLM_INFLIGHT}) → 挂起(可重派), 不判死"
                    )
                    ctx.last_error = (
                        f"子代理首调 LLM {_budget_s:.0f}s 无响应"
                        f"（并发 {_LLM_INFLIGHT} 个在飞，provider 慢/排队）"
                        f"→ 已挂起，可重派；主代理急需结果请自行批量读"
                    )
                    ctx.exit_reason = "llm_unavailable_suspended"
                    ctx._llm_suspended_cause = "first_call_timeout"
                    ctx._first_call_budget = _budget_s
                else:
                    logger.debug("LLM 调用超时")
                    ctx.last_error = "LLM 调用超时"
                    ctx.exit_reason = "llm_timeout"
                ctx.interrupted = True
                break
            except Exception as e:
                logger.debug(f"LLM 调用失败: {e}")
                ctx.last_error = f"LLM 调用失败: {e}"
                ctx.exit_reason = "llm_error"
                ctx.interrupted = True
                return  # 立即返回，避免累加 consecutive_idle_rounds
        # ponytail: 文本轮次记账（deepseek-harness: 无工具调用=完成的轮次，
        # 是否续轮由主循环 goal-round 逻辑决策，这里只做记录，不强制不限制）
        if _round_idle:
            ctx.consecutive_idle_rounds = getattr(ctx, "consecutive_idle_rounds", 0) + 1
            # 2026-11-07 (方案弹窗数据通道): 纯文本轮存 **unpack 后的正文** 进 _pending_reply。
            # 旧实现存原始 JSON _last_reply — JSON 壳把真实换行转义成 \n 字面量, 下游
            # 按文本匹配的消费者 (on_plan_check 的方案呈示捕获) 行锚定正则直接失配 →
            # cli.py 实跑里 LLM 给了编号方案却不弹窗 (session 87309558 定位)。
            # 下游兼容: on_tool_invoke / _declared_answer_without_file / L7048 都带
            # JSON 兜底提取, 给它们纯文本是等价的更优输入。悬空 chunk (_plain 已被置空)
            # 退回原始值, 与旧行为一致。
            ctx._pending_reply = _plain or _last_reply
            # 2026-10-29 (对话视图): 纯文本轮 (无工具调用) 的发言同样进总线 —
            # 子代理/主代理的收尾结论才算"说完了"那一刻的话。派发到 SAY 走同一
            # 渲染通道; 提取失败/空串由 say_from_ctx 自己吃掉, 纯旁路。
            try:
                from core.multi_agent_v2.agents.subagent.events import say_from_ctx

                _idle_text = _last_reply or ""
                if _idle_text.startswith("{"):
                    _idle_extracted = _extract_text_from_json(_idle_text) or ""
                    _idle_text = (
                        "" if _is_raw_json_chunk(_idle_extracted) else _idle_extracted
                    )
                say_from_ctx(ctx, _idle_text)
            except Exception:
                pass

    async def on_tool_invoke(self, ctx: RunContext) -> None:
        """执行工具调用"""
        if not hasattr(ctx, "_pending_tool_calls") or not ctx._pending_tool_calls:
            return

        tool_calls = ctx._pending_tool_calls
        ctx._pending_tool_calls = None

        # 同轮内相同 (tool_name + 参数) 去重（必须在 assistant 消息构建前）
        if tool_calls:
            _seen = set()
            _unique = []
            for _tc in tool_calls:
                if not isinstance(_tc, dict):
                    logger.debug(f"跳过非 dict 工具调用: {type(_tc).__name__}")
                    continue
                _fn = _tc.get("function", {})
                if not isinstance(_fn, dict):
                    _fn = {}
                _args = _fn.get("arguments", {})
                if isinstance(_args, str):
                    try:
                        _args = json.loads(_args)
                    except (json.JSONDecodeError, TypeError):
                        _args = {}
                _key = (_fn.get("name", ""), json.dumps(_args, sort_keys=True))
                if _key not in _seen:
                    _seen.add(_key)
                    _unique.append(_tc)
            if len(_unique) < len(tool_calls):
                logger.debug(f"去重: {len(tool_calls)}→{len(_unique)} 个工具调用")
            tool_calls = _unique

        # 防御：模型可能返回 function 为非 dict（如字符串），导致后续
        # .get("function", {}).get("name") 报 'str' object has no attribute 'get'。
        # 确保每个 tool_call 的 function 是 dict，后续所有站点安全。
        for _tc in tool_calls:
            if not isinstance(_tc.get("function"), dict):
                _tc["function"] = {}

        # ── 先累积 assistant 消息（含 tool_calls）到对话历史 ──
        # 顺序必须：assistant(tool_calls) → tool_result → tool_result → ...
        # 否则 DeepSeek 等 OpenAI 兼容 API 返回 400
        _reply = (ctx._pending_reply or "").strip()
        # ponytail: 解析 JSON 格式回复，提取纯文本 + reasoning_content
        _reply_text = _reply
        _reasoning = ""
        if _reply.startswith("{"):
            _parsed = safe_parse_json(_reply)
            _extracted_text = ""
            _reasoning = ""
            for _c in _parsed.get("choices", []):
                _m = _c.get("message", {})
                _content = _m.get("content", "")
                if _content:
                    _extracted_text = _content
                _reasoning = _m.get("reasoning_content", "") or ""
            # P0-1: 若提取后仍为空 (悬空 chunk)，清掉防止 raw JSON 泄漏
            if not _extracted_text and _is_raw_json_chunk(_reply):
                _reply_text = ""
            else:
                _reply_text = _extracted_text or _reply
        # 2026-10-29 (对话视图): 本轮发言进总线 — 放在 tool_calls 分支之前,
        # 不管这轮调不调工具, "它说了什么"都该被看到。emit/say 内吞异常, 纯旁路。
        try:
            from core.multi_agent_v2.agents.subagent.events import say_from_ctx

            say_from_ctx(ctx, _reply_text)
        except Exception:
            pass
        if tool_calls:
            _msg = {"role": "assistant", "content": _reply_text}
            if _reasoning:
                _msg["reasoning_content"] = _reasoning
            _history_calls = []
            _used_tc_ids = set()
            for _idx, _tc in enumerate(tool_calls):
                _tc_fn = _tc.get("function", {})
                _tc_name = _tc_fn.get("name", "")
                _tc_id = str(
                    _tc.get("id") or f"call_{_tc_name}_{ctx.react_depth}_{_idx}"
                )
                # 同一批里若模型给出重复/缺失 id，补唯一后缀并**写回 tc** —
                # 后续 tool 消息用的必须是同一个 id，否则 OpenAI/DeepSeek 直接 400。
                if _tc_id in _used_tc_ids:
                    _suffix = 1
                    while f"{_tc_id}_{_suffix}" in _used_tc_ids:
                        _suffix += 1
                    _tc_id = f"{_tc_id}_{_suffix}"
                _used_tc_ids.add(_tc_id)
                _tc["id"] = _tc_id
                _args = _tc_fn.get("arguments", {})
                if not isinstance(_args, str):
                    _args = json.dumps(_args, ensure_ascii=False)
                _history_calls.append(
                    {
                        "id": _tc_id,
                        "type": "function",
                        "function": {
                            "name": _tc_name,
                            "arguments": _args,
                        },
                    }
                )
            if _history_calls:
                _msg["tool_calls"] = _history_calls
            ctx._conversation_history.append(_msg)
            # M8: 子代理"决定调哪些工具"这一步也入 SQLite — assistant 行附 tool_calls
            # 摘要, 崩溃后能定位最后一次 LLM 决策及其待执行调用。
            if getattr(ctx, "_is_subagent", False):
                _sqlite_log_message(
                    ctx,
                    "assistant",
                    _reply_text or _reply,
                    {
                        "round": ctx.react_depth,
                        "tool_calls": [c["function"]["name"] for c in _history_calls],
                    },
                    require_subagent=True,
                )

        prefix = self._get_prefix(ctx)
        # 延迟观察队列: P1 丢弃反馈由兄弟方法 on_llm_invoke 排进
        # ctx._deferred_tool_messages（on_llm_invoke 内引用兄弟方法的局部必
        # NameError, 2026-11-29 ARC 重测 16 题现场）; 本方法开头排空合并进
        # 本地队列, 与工具执行段的追加一起, 在整批 tool 消息之后入历史。
        _deferred_tool_messages = list(
            getattr(ctx, "_deferred_tool_messages", None) or []
        )
        ctx._deferred_tool_messages = []

        # 执行工具调用
        if tool_calls:
            # 显示本步要执行的工具及其来源 (内置/插件/MCP), 提升可观测性
            if not prefix:
                _tool_labels = []
                for _tc in tool_calls:
                    _tn = _tc.get("function", {}).get("name", "?")
                    _tag = self._tool_source_label(_tn, ctx)
                    _tool_labels.append(f"{_tn}[{_tag}]")
                print(f"{prefix}    \033[36m⇢ 工具: {' · '.join(_tool_labels)}\033[0m")
            # T6: 并行批在执行前统一清掉上一批的"已取消"标记, 并把
            # _perm_batch_in_flight 置位, 让批内每次 execute_tool_call 都不再
            # 误清 _perm_batch_denied (单工具调用路径, 批外时才会清)。
            # 修⑦ (2026-11-04, P1-1 缺口①): 工具批**起跑**即刷活动戳 — 对齐
            # Claude Code「工具在飞推迟判死」: 长 read 批次 (execute_shell 等)
            # 之间 60s 不再被 60s idle 看门狗误杀 (旧实现只在工具批**成功结果**
            # 时刷 react_core.py:4283, 批内执行期间 idle 持续累加, 一个 90s 的
            # shell 批次跑完前 idle 看门狗先判死)。起跑刷一次是「非全静」信号,
            # 不给具体进展语义; 批内每个工具成功仍在 4283 处单独刷 (成功才续命,
            # 失败不刷, 让连续失败触发 idle 掐断的旧语义不变)。
            if ctx is not None:
                try:
                    _touch_agent_activity(ctx)
                except Exception:
                    pass
                try:
                    # 2026-11-15 (P1): 标记「工具在飞」—— spawn 侧 stall 看门狗据此刻
                    # 切到更宽的窗口（工具自己可能跑满 600s 预算，不能用空闲窗口判死）。
                    _busy = getattr(ctx, "_busy_ref", None)
                    if _busy is not None:
                        _busy[0] = time.monotonic()
                except Exception:
                    pass
                try:
                    ctx._perm_batch_denied = False
                    ctx._perm_batch_in_flight = True
                    # M3/TUI 设计稿§1「意图先于命令」: 把本轮 LLM 意图(要干嘛)
                    # 挂到 ctx, 供 tool_executor 在 TOOL_START 事件带上, 主区按
                    # 意图渲染而非倾倒命令原文。
                    # 2026-10-26 修正: 旧实现优先用 reasoning → 步骤标题变成模型
                    # 思考碎片（现场 `✓ 用户说的是"继续上次…"`）。改为按工具名+参数
                    # 生成人话（"写 hello.md" / "执行 pytest"），reasoning 只单独留档。
                    # 2026-10-26 补: 并行批里每个工具的意图要分开（旧实现整批共用
                    # 一个 "读 a.md · 读 b.md" 标题，两条步骤都显示同一个批次标题）。
                    _step_intents = {}
                    for _tc in tool_calls:
                        _tn = _tc.get("function", {}).get("name", "")
                        _step_intents.setdefault(_tn, deque()).append(
                            humanize_tool_intent([_tc])[:80]
                        )
                    ctx._step_intents = _step_intents
                    _step_intent = humanize_tool_intent(tool_calls)
                    ctx._step_intent = _step_intent[:80]
                    ctx._step_reasoning = (_reasoning or _reply_text or "").strip()[
                        :200
                    ]
                except Exception:
                    pass
            # 并行执行
            results = await execute_tool_calls_parallel(
                tool_calls,
                ctx=ctx,
                execute_fn=lambda tc, c: self._execute(tc, c),
                max_concurrent=ctx.max_concurrent_tools,
            )
            if ctx is not None:
                try:
                    ctx._perm_batch_in_flight = False
                except Exception:
                    pass
                try:
                    # 2026-11-15 (P1): 批结束 → 清「工具在飞」标记（回到空闲窗口判活）
                    _busy = getattr(ctx, "_busy_ref", None)
                    if _busy is not None:
                        _busy[0] = 0.0
                except Exception:
                    pass

            # 处理结果
            # 2026-10-23: 所有非 tool 消息（additionalContexts / write_file 系统观察）
            # 必须**攒到整批 tool 消息之后**再入历史。OpenAI 协议要求 assistant 的每个
            # tool_call 后面紧跟对应 role=tool 消息；旧实现每处理完一个 write_file 就
            # 插一条 user 观察，并行两个 write_file 时变成
            # assistant(tool_calls=[A,B]) → tool A → user → tool B → DeepSeek 400
            # "insufficient tool messages following tool_calls message"（真实评测现场）。
            for tc, result in zip(tool_calls, results):
                tool_name = tc.get("function", {}).get("name", "")
                ok = result.get("success", False)

                # 格式化结果
                arguments = safe_parse_json(tc.get("function", {}).get("arguments", ""))

                result_text = format_tool_result(
                    tool_name,
                    (
                        result.get("result")
                        if result.get("result") is not None
                        else result
                    ),
                    ok,
                    arguments,
                )
                from core.multi_agent_v2.agents.output_bounder import bound_tool_output
                from core.multi_agent_v2.tools.tool_result import extract_command

                # 2026-11-26: 透传命令文本 → bound_tool_output 用动态限额
                # (长上下文命令已放大到 50000, 这里不再被 5000 砍回)。
                result_text = bound_tool_output(
                    tool_name, result_text, extract_command(arguments)
                )
                # DB 归档用完整正文（LLM 上下文仍用上面的 result_text）
                _db_result_text = _format_tool_result_for_db(
                    tool_name,
                    (
                        result.get("result")
                        if result.get("result") is not None
                        else result
                    ),
                    ok,
                    arguments,
                )

                # P3 (2026-10-20): 记一行"已执行事实" (供每轮 system 注入); 写操作让
                # shell 回放存档失效 — 文件变了, 旧输出不能再当"最新结果"回放。
                try:
                    _record_done_tool(ctx, tool_name, arguments, ok, result_text)
                    if ok and tool_name in ("write_file", "edit_file"):
                        from core.multi_agent_v2.tools.tool_registry import (
                            invalidate_shell_replays,
                        )

                        invalidate_shell_replays(
                            str(getattr(ctx, "_session_id", "") or "")
                        )
                except Exception:
                    pass

                # 保存到上下文
                ctx.tool_results.append(
                    {
                        "tool_call": {"name": tool_name, "arguments": arguments},
                        "success": ok,
                        "result": result.get("result", {}),
                        "quality": result.get("quality", "unknown"),
                    }
                )

                # 2026-11-15 (P2): 「预算到点」事实记账 —— 编排层结局分级/重派指令
                # 需要知道"这轮是被 timeout 砍的, 不是任务本身失败"。工具返回的
                # `metadata.timed_out` 在 ctx.tool_results 里会被丢掉（只留 result），
                # 所以在这里单独收一份, 出口经 `_collect_output_evidence` 透传。
                try:
                    from core.multi_agent_v2.tools.timeout_policy import (
                        is_timeout_result,
                    )

                    if is_timeout_result(result, tool_name):
                        if getattr(ctx, "_tool_timeouts", None) is None:
                            ctx._tool_timeouts = []
                        _targs = arguments if isinstance(arguments, dict) else {}
                        _entry = {
                            "tool": tool_name,
                            "command": str(
                                _targs.get("command") or _targs.get("code") or ""
                            )[:200],
                            "timeout_s": _targs.get("timeout"),
                        }
                        # 2026-12-20 P0: 超时若已**自动转后台** → 把钥匙带进事实,
                        # 编排/子代理据此说「别重发、用 wait_shell 拉」而不是「加大 timeout 重发」。
                        _rmeta = result.get("metadata") if isinstance(result, dict) else None
                        if isinstance(_rmeta, dict) and _rmeta.get("auto_backgrounded"):
                            _entry["auto_backgrounded"] = True
                            _entry["background_task"] = str(_rmeta.get("background_task") or "")
                            _entry["spill"] = str(_rmeta.get("spill") or "")
                        ctx._tool_timeouts.append(_entry)
                except Exception:
                    pass

                # 环境即记忆 (2026-10-27): 工具流水落一行 → runs/<sid>/evidence.md。
                # 只记索引（工具/成败/参数摘要/结果大小），原文仍在 SQLite；失败静默。
                try:
                    from core.memory import run_state as _rs_ev

                    _rs_ev.append_evidence(
                        ctx,
                        tool_name,
                        ok,
                        arguments,
                        result.get("result", {}),
                    )
                except Exception:
                    pass

                # 2026-12-17 checkpoint-truth: 每步轻量刷新客观事实账本内存镜像
                # (只重算工具回执/进度/声称, 不跑 git)。开关关闭时 touch 直接返回。
                try:
                    from core.memory import fact_ledger as _fl
                    _fl.touch(ctx)
                except Exception:
                    pass

                # 子代理空闲看门狗: 成功工具结果刷新活动戳 (失败不刷新, 让连续失败触发 idle 掐断)
                # stallMs: 同步刷 agent.last_activity_ref（编排层轮询用），主代理也刷
                if ok:
                    _touch_agent_activity(ctx)
                    # min_progress 产出判据 (2026-11-05, 批 4 修⑩): 只有真写盘才算
                    # 「有产出」。read_file / execute_shell 成功只算活动, 不算写盘 ——
                    # 现场 run 1793803589 里 render/sound 已写成功却被判「必需文件 0 写」。
                    if tool_name in ("write_file", "edit_file"):
                        _touch_agent_write(ctx)

                # Layer 6a 循环检测修正 (2026-10-15): 记录本会话成功写入过的文件 —
                # 反复读"自己刚写过的文件"不构成死循环, 供 5 次阈值降级为强制作结。
                if ok and tool_name in ("write_file", "edit_file"):
                    _warg = arguments if isinstance(arguments, dict) else {}
                    _wpath = (
                        _warg.get("path")
                        or _warg.get("file_path")
                        or _warg.get("filepath")
                        or ""
                    )
                    if _wpath:
                        try:
                            ctx._written_file_paths.add(
                                os.path.abspath(os.path.expanduser(_wpath))
                            )
                        except Exception:
                            pass

                # 账本 role=tool 落流水（V2 修复 4B.1: 中间过程可追溯）——
                # 子代理不写账本（短平快任务防账本膨胀, 对齐 coordinator N1-写侧）；
                # content = 关键参数 + 结果首 500 字, tool_args = 参数摘要
                _args = arguments if isinstance(arguments, dict) else {}
                _ledger_args = ""
                if tool_name == "orchestrate":
                    # depends_on 边入 tool_args（DAG 面板唯一边源, 见 _orchestrate_ledger_args）
                    _ledger_args = _orchestrate_ledger_args(_args)
                else:
                    for _k in (
                        "command",
                        "path",
                        "url",
                        "query",
                        "file_path",
                        "pattern",
                    ):
                        if _args.get(_k):
                            _ledger_args = f"{_k}={_args[_k]}"
                            break
                # 提权降问绝对红线 (2026-11-09 plan 包②): 密码**永不**进账本/
                # SQLite/LLM context。handler 层命中密码通道时只在 args 留布尔占位
                # "password_used" (原文密码不进 args 任何字段 — args 是账本/
                # LLM context 共享面); 此处把占位写进摘要, 审计可见"用了密码",
                # 但账本里永远取不到密码本身。
                if _args.get("password_used"):
                    _ledger_args = (
                        f"{_ledger_args}; password_used=true"
                        if _ledger_args
                        else "password_used=true"
                    )
                # C1: 账本工具流水结果保留 8000（JSONL 单一真相源，full 路径封顶
                # 也是 8000）；_tool_data_msg["result"] 仍单独 [:500]，SQLite 面不变。
                _ledger_result = str(result.get("result", ""))[:8000] or (
                    "ok" if ok else "failed"
                )
                _tool_data_msg = {
                    "tool_name": tool_name,
                    "success": ok,
                    "args": _ledger_args[:200],
                    "result": _ledger_result[:500],
                }
                # DB content 用完整结果 + 存档路径；账本仍用 500 字摘要（防膨胀）
                _db_tool_content, _tool_data_msg = _db_tool_record(
                    tool_name, _db_result_text, result_text, _tool_data_msg
                )
                # C7: 工具行落账单一入口（_emit_tool_row）—— 账本（全量，主/子都写）
                # + SQLite（主代理普通 / 子代理 require_subagent 热路径）。旧实现子代理
                # 工具行刻意不写账本，是 JSONL 单一真相源对子代理会话的最后一块缺口。
                _emit_tool_row(
                    ctx,
                    tool_name,
                    ok,
                    _ledger_result,
                    _ledger_args,
                    _db_tool_content,
                    _tool_data_msg,
                )

                # ponytail: 记录失败方案，防止重复尝试
                if not ok and tool_name in (
                    "execute_shell",
                    "execute_python",
                    "fetch_url",
                    "write_file",
                    "web_search",
                ):
                    if not hasattr(ctx, "_failed_approaches"):
                        ctx._failed_approaches = []
                    _args_copy = {
                        k: v
                        for k, v in arguments.items()
                        if k in ("command", "url", "mode")
                    }
                    _args_summary = "; ".join(f"{k}={v}" for k, v in _args_copy.items())
                    _err_text = (
                        str(result.get("result", {}).get("error", ""))
                        or str(result.get("result", ""))[:100]
                    )
                    ctx._failed_approaches.append(
                        {
                            "tool": tool_name,
                            "args_summary": _args_summary[:80],
                            "error": _err_text[:200],
                        }
                    )
                    if len(ctx._failed_approaches) > 50:
                        ctx._failed_approaches = ctx._failed_approaches[-50:]

                # ponytail: 成功获取数据后标记，防止重复搜索
                if ok and tool_name in (
                    "fetch_url",
                    "web_search",
                    "hot_search",
                    "fetch_json",
                ):
                    _raw = str(result.get("result", {}))
                    # 中文热搜 + 英文 trending/搜索结果均可触发
                    _data_keywords = (
                        "热搜",
                        "热度:",
                        "条热搜",
                        "条/榜单",  # 中文
                        "trending",
                        "stars",
                        "fork",
                        "repository",  # 英文 GitHub
                        "results",
                        "search results",  # 通用搜索
                    )
                    if any(kw in _raw.lower() for kw in _data_keywords):
                        ctx._data_fetched = True
                    else:
                        # ponytail: 关键词不命中（反爬页/格式变化）→ 按成功次数兜底：
                        # ≥2 次成功搜索（结果实质内容 ≥300 字符）即视为数据阶段完成
                        ctx._search_success_count = (
                            getattr(ctx, "_search_success_count", 0) + 1
                        )
                        if ctx._search_success_count >= 2 and len(_raw) >= 300:
                            ctx._data_fetched = True
                    if getattr(ctx, "_data_fetched", False):
                        logger.info("数据已获取，后续将隐藏搜索工具防止重复")
                        # P1: 纯过程类 nudge → 改为事后诊断，不再强制指令
                        # 原强制："数据已获取完毕。直接用 write_file 在桌面生成报告，不要再用 execute_python，不要再搜索。"
                        logger.info(
                            "[P1 诊断] 数据已就绪，建议模型自行决定写报告或继续探查，不强制 write_file"
                        )

                # 打印结果 — 人话格式: ◆ 工具意图(人话) · ✓/✗ · 结果摘要首行
                # M3: 长命令默认折叠截断 (无 [展开] 死标记 — 非交互打印路径无折叠态可切), 不刷屏
                status = "\033[32m✓\033[0m" if ok else "\033[31m✗\033[0m"
                _intent = args_summary(tool_name, arguments)
                # 长命令折叠: execute_shell 的命令原文 > _LONG_COLLAPSE 字 → 截断摘要
                _LONG_COLLAPSE = 40
                _cmd_raw = ""
                if (
                    arguments
                    and isinstance(arguments, dict)
                    and tool_name == "execute_shell"
                ):
                    _cmd_raw = str(arguments.get("command", "") or "")
                if _cmd_raw and len(_cmd_raw) > _LONG_COLLAPSE:
                    _intent = _intent[: _LONG_COLLAPSE - 1] + "…"
                print(
                    f"  \033[1;37m◆\033[0m \033[1m{tool_name}\033[0m · {_intent}  ·  {status}"
                )
                # ✓/✗ 后跟结果摘要首行 (失败则写 error), edit_file 成功时 diff 走下方专门分支
                if not (ok and tool_name == "edit_file"):
                    _res_summary = result_summary(ok, result.get("result", ""))
                    if not ok:
                        _r = result.get("result")
                        _err = _r.get("error", "") if isinstance(_r, dict) else ""
                        _res_summary = _err or _res_summary
                    print(f"      \033[2m{_res_summary}\033[0m")

                # edit_file 额外显示 diff
                if ok and tool_name == "edit_file":
                    raw = result.get("result", {})
                    if isinstance(raw, dict):
                        diff = raw.get("diff", "")
                        if diff:
                            for line in diff.splitlines():
                                if line.startswith("+"):
                                    print(f"    \033[32m{line}\033[0m")
                                elif line.startswith("-"):
                                    print(f"    \033[31m{line}\033[0m")
                                elif line.startswith("@@"):
                                    print(f"    \033[36m{line}\033[0m")

                # ── 累积 tool 结果到对话历史（紧跟在 assistant 消息之后）──
                # 官方 ReAct 模式：使用结构化 ObservationMessage，包含完整工具执行信息和摘要
                _tool_id = tc.get("id", f"call_{tool_name}_{ctx.react_depth}")
                # 校验失败时也写入对话历史（让LLM看到错误并修正参数）
                # 之前跳过会导致LLM不知道为何失败，重复错误调用
                if result.get("_validation_error"):
                    # 记录错误结果到历史，但标记为失败
                    _validation_err = str(result.get("error", "参数校验失败"))
                    # 使用结构化 ObservationMessage
                    from .middleware import ObservationMessage
                    obs = ObservationMessage(
                        tool_name=tool_name,
                        arguments=arguments if isinstance(arguments, dict) else {},
                        result={"error": _validation_err[:500]},
                        success=False,
                        error=_validation_err[:500],
                        summary=f"✗ {tool_name} 参数校验失败: {_validation_err[:100]}",
                        tool_call_id=_tool_id,
                    )
                    ctx._conversation_history.append(obs.to_dict())
                    # 重置空转计数（有工具调用，只是参数错误）
                    ctx.consecutive_idle_rounds = 0
                    continue

                _tool_content = result_text
                # 2026-11-23: read_file 48K 预算 / 其它工具 8K 截断（JS编排 integrator
                # 需要完整读取上游 .js 模块才能集成，否则 completion_contract 判"缺少
                # 必需文件"→ 整条 DAG 失败）。抽成纯函数便于守卫测试。
                _tool_content = _truncate_tool_content(tool_name, _tool_content)

                # 创建结构化 ObservationMessage
                from .middleware import ObservationMessage
                _arguments = arguments if isinstance(arguments, dict) else {}
                obs = ObservationMessage.from_tool_result(
                    tool_name=tool_name,
                    arguments=_arguments,
                    result=result,
                    tool_call_id=_tool_id,
                )
                # 保存结构化观察到对话历史
                _hist_entry = obs.to_dict()
                # 2026-11-06 视觉能力面: read_file 图片分支的 base64 挂 _image 键
                # (不进正文), 组 LLM 消息时 _apply_vision_parts 按 provider 能力
                # 注入 image_url part。历史条目本身保持 text + 元数据键, 落盘不带 b64。
                _img_meta = _tool_result_image_metadata(result)
                if _img_meta:
                    _hist_entry["_image"] = _img_meta
                ctx._conversation_history.append(_hist_entry)

                # 同时保存到 ctx.tool_results 供其他组件使用（保持兼容）
                ctx.tool_results.append(
                    {
                        "tool_call": {"name": tool_name, "arguments": _arguments},
                        "success": ok,
                        "result": result.get("result", {}),
                        "quality": result.get("quality", "unknown"),
                        "observation": obs,  # 新增：关联结构化观察
                    }
                )
                # ── 修复(记忆): 记录"产出的文件/报告"到跨回合产物清单 ──
                # 用户反馈"它知道上回合聊了什么，但不知道生成了什么"——因为对话历史
                # 只存 tool_calls 名字和 content 文本，没记"产物文件路径"。
                # 这里对可能产出的工具(写文件/报告/搜索结果)统一记录产物，让 LLM
                # 下回合能清晰看到"我上回合生成了 xxx.html/xxx.md"。
                if ok and tool_name in (
                    "write_file",
                    "edit_file",
                    "fetch_url",
                    "web_search",
                ):
                    _artifact_path = ""
                    if tool_name in ("write_file", "edit_file"):
                        _artifact_path = (
                            str(arguments.get("path", "") or "") if arguments else ""
                        )
                    elif tool_name in ("fetch_url", "web_search"):
                        # 搜索结果不是文件, 但记录查询词/来源避免重复+作为上下文锚点
                        _artifact_path = (
                            str(
                                arguments.get("url", "")
                                or arguments.get("query", "")
                                or ""
                            )
                            if arguments
                            else ""
                        )
                    if _artifact_path:
                        _art = getattr(ctx, "_artifacts", None)
                        if _art is None:
                            ctx._artifacts = ["", ""]  # 前两个占位，第3个起真实
                        ctx._artifacts.append(_artifact_path)
                        # 只保留最近 5 个
                        if len(ctx._artifacts) > 7:
                            ctx._artifacts = ctx._artifacts[-5:]
                # ponytail + deepseek 风格：工具可附带 additionalContexts 作为下一步强提示。
                # 让工具作者决定 agent 该看到什么补充语境（观察质量下沉到工具层）
                for _extra in (
                    result.get("_extra_contexts") if isinstance(result, dict) else []
                ) or []:
                    _deferred_tool_messages.append(
                        {
                            "role": "user",
                            "content": f"[Tool context: {tool_name}] {_extra}",
                        }
                    )

                # 文件验证（write_file 特殊处理）
                if ok and tool_name == "write_file":
                    path = arguments.get("path", "")
                    content = arguments.get("content", "")
                    if path and content:
                        expanded_path = os.path.expanduser(path)
                        try:
                            if os.path.exists(expanded_path):
                                with open(expanded_path, "r", encoding="utf-8") as f:
                                    actual = f.read()
                            else:
                                actual = None
                        except Exception:
                            actual = None
                        warnings = validate_file_content(
                            path, content, actual, ctx, agent=None
                        )
                        qa_passed = not warnings  # 无警告 = 通过

                        # ── 系统自动 observe：回读验证交付物，结果喂回 LLM ──
                        # 解决"写完交付物立即结束、无验证、observe 结果没回传"的问题
                        _has_pending_sections = False
                        if actual is not None:
                            _has_pending_sections = _has_unfilled_sections(actual)
                            # 2026-10-22 复跑: 1.4KB 骨架 + 4 个 SECTION 占位竟被
                            # qa_passed 当交付物 → 注入"强制终止" → 覆盖率门来不及救。
                            # 有未填充 SECTION 时不算已验证, 也不注入强制终止。
                            ctx._deliverable_verified = (
                                _deliverable_verified_after_write(actual, qa_passed)
                            )

                        if actual is not None and _has_pending_sections:
                            # 小骨架 → 未完成，引导分段填充；重写 ≥2 次 → 禁止整写
                            _rw = getattr(ctx, "_section_rewrite_count", 0) + 1
                            ctx._section_rewrite_count = _rw
                            if _rw >= 2:
                                _obs_note = (
                                    f"【系统观察】你已对 {expanded_path} 整文件重写 {_rw} 次但仍是小骨架！"
                                    f"禁止再 write_file 重写。正确做法：read_file 查看内容后，对每个占位符"
                                    f"调用 edit_file(old_string='<!-- SECTION: 标题 -->', new_string=该节内容)。"
                                )
                            else:
                                _obs_note = (
                                    f"【系统观察】骨架已写入 {expanded_path}（{len(actual)} 字节），"
                                    f"还有未填充的 SECTION 占位。请用 edit_file 逐节填充。"
                                )
                            # 2026-10-07 修复: 原 role=tool + tool_call_id=f"observe:{path}"
                            # 是孤儿消息 — 前置 assistant 无匹配 tool_calls id → DeepSeek
                            # 400 "tool must respond to preceding tool_calls"。
                            # 对齐 :1815 _extra_contexts 模式: role=user 纯文本注入。
                            # 2026-10-23: 入 deferred 队列，整批 tool 消息之后再追加。
                            _deferred_tool_messages.append(
                                {
                                    "role": "user",
                                    "content": _obs_note,
                                }
                            )
                        if (
                            actual is not None
                            and qa_passed
                            and not _has_pending_sections
                            and not getattr(ctx, "_fi_consumed", False)
                        ):
                            # P1: 纯过程类 nudge → 改为事后诊断，不再强制 update_goal(complete)
                            # 正向完成门 (下方独立 if) 已处理完成判定，此处仅记录诊断信息
                            logger.info(
                                f"交付物验证通过，已就绪等待模型收尾: {expanded_path} ({len(actual)} 字节)"
                            )
                            _obs_note = (
                                f"【系统观察】✅ 交付物验证通过！{expanded_path} "
                                f"共 {len(actual)} 字节，结构/语法有效。"
                                f"任务已完成，请直接调用 update_goal(action='complete') 结束。"
                            )
                            _deferred_tool_messages.append(
                                {
                                    "role": "user",
                                    "content": _obs_note,
                                }
                            )

                        if (
                            qa_passed
                            and not _has_pending_sections
                            and not getattr(ctx, "_is_subagent", False)
                            and getattr(ctx, "react_depth", 0) >= 1
                        ):
                            # 正向完成信号门 (2026-10-16, 治"刹不住脚"): 第 2 轮起 (react_depth>=1)
                            # 交付物验证通过 + 任务为产出型 → 立即收尾, 不进质量改进、不诱导 read 探查。
                            # react_depth>=1 约束: 首轮写+observe 的 observe note 须正常喂给 LLM
                            # (test_regress_observe_message_not_orphan_tool 守卫), 不在首轮截断。
                            # 对齐 OpenCode stop_reason 模型: 产物生成即 end_turn, 刹住后续轮惯性打转。
                            _td_qc = _classification_task(ctx)[:300]
                            _is_prod_qc = not any(
                                n in _td_qc for n in _PROD_NEGATIONS
                            ) and _production_hits_unnegated(_td_qc)
                            if _is_prod_qc and not getattr(
                                ctx, "_data_ref_blocked", False
                            ):
                                _ran = _has_run_after_last_write(ctx)
                                if not _ran:
                                    ctx._verification_unverified = True
                                # 2026-10-25: 代码类交付物"写完没跑" → 催真跑。
                                # 每文件最多 2 次 (跑挂了→改→再跑 是正常循环);
                                # 用尽后放行, 文案如实标"未检测到运行" —— 绝不死锁。
                                _nudge_n = int(getattr(ctx, "_run_nudge_count", 0) or 0)
                                _need_run_first = (
                                    not _ran
                                    and _is_code_artifact(expanded_path)
                                    and _nudge_n < 2
                                )
                                if _need_run_first:
                                    ctx._run_nudge_count = _nudge_n + 1
                                    ctx.forced_instructions = "必须先跑再交卷"
                                    # P1: 纯过程类 nudge → 改为事后诊断，不再强制先运行
                                    # 模型自行决定是否运行；如不运行，最终答案会如实标"未检测到运行"
                                    logger.info(
                                        f"正向完成门: 代码交付物无运行证据（仅诊断，不强制）: {expanded_path}"
                                    )
                                elif not getattr(ctx, "final_answer", None):
                                    ctx.final_answer = (
                                        f"✅ 交付物已生成并验证: {expanded_path}"
                                        if _ran
                                        else f"✅ 交付物已生成: {expanded_path}"
                                        f"（静态检查通过；未检测到运行/验收记录）"
                                    )
                                if not _need_run_first:
                                    ctx.interrupted = True
                                    ctx.exit_reason = "deliverable_complete"
                                    logger.info(
                                        f"正向完成信号门: {expanded_path} 验证通过 → deliverable_complete"
                                    )

                            # 质量改进：默认关，XIAOLEI_QUALITY_IMPROVE=1 才开（治"验证通过又诱导读文件"）
                            if os.environ.get("XIAOLEI_QUALITY_IMPROVE") == "1":
                                _qi = "质量改进：建议对交付物进行二轮审查（内容完整性、与任务要求的对齐、可读性）。"
                                if ctx.forced_instructions:
                                    ctx.forced_instructions += "\n" + _qi
                                else:
                                    ctx.forced_instructions = _qi

        # ── 整批 tool 消息结束后，再追加 additionalContexts / 系统观察 ──
        # 保证 assistant(tool_calls) 与所有 role=tool 响应严格连续（OpenAI 协议）。
        # (2026-11-29 去重: 此处原有两段完全相同的 extend 块 — 合并疤痕,
        #  延迟观察会被注入历史两次; 只留一段。)
        if tool_calls and _deferred_tool_messages:
            ctx._conversation_history.extend(_deferred_tool_messages)

        # ── P0-1 步骤级断点 (2026-10-20, deerflow 复盘) ──
        # 旧行为: files_touched 只在**轮末** checkpoint 落盘。实测 4 个子代理
        # 300s 内连一轮都没跑完 → 轮末写点从未执行 → partial.files_read=[]。
        # 明明读了 20 个文件, 主代理和 `-c` 续接拿到的却是"什么都没干"。
        _persist_step_checkpoint(ctx)

    async def _execute(self, tc: dict, ctx: Optional[RunContext] = None) -> dict:
        """执行单个工具调用（委托给 tool_executor）"""
        return await execute_tool_call(
            tc,
            chain=ctx._chain if ctx else None,
            ctx=ctx,
            tool_defs=ctx.tool_defs if ctx else None,
        )

    def _tool_source_label(self, tool_name: str, ctx) -> str:
        """工具来源标签: 内置/插件:name/MCP — 用于实时显示, 单点来源 (对齐 AGENTS.md 工具系统节)"""
        # 双路兜底: ① lookup_server 查 OpenAI 函数格式 ctx.tool_defs 的 _server;
        # ② tool_defs 缺省/查不到时退到 ctx._tool_cache (ToolDefinition, 带 .server)。
        # 格式差异 (函数 dict vs dataclass) 是两条工具发现路径 (adapter vs 直注册) 的历史遗留。
        _srv = ""
        try:
            _srv = lookup_server(tool_name, ctx.tool_defs or [])
        except Exception:
            _srv = ""
        if not _srv:
            for _t in getattr(ctx, "_tool_cache", None) or []:
                if (
                    getattr(_t, "name", None) == tool_name
                    or getattr(_t, "tool_name", None) == tool_name
                ):
                    _srv = getattr(_t, "server", "") or ""
                    break
        if _srv == "__builtin__":
            return "内置"
        if _srv == "__mcp__":
            return "MCP"
        if _srv:
            return f"插件:{_srv}"
        return "工具"

    async def _rag_query(self, query: str) -> str:
        """RAG 检索增强"""
        try:
            from core.search.rag_search_engine import RAGSearchEngine

            engine = RAGSearchEngine()
            result = await engine.search_and_learn(
                query, max_results=3, learn=False, use_query_cache=True
            )
            items = result.get("results", result.get("items", []))
            if items:
                return "\n".join(
                    f"- {r.get('content', r.get('text', ''))[:200]}" for r in items if r
                )
        except Exception as e:
            logger.debug(f"RAG 检索失败: {e}")
        return ""

    async def _summarize_history(self, old_messages: list) -> str:
        """LLM 压缩旧消息为结构化摘要（OpenCode 风格）"""
        if not old_messages:
            return ""
        lines = []
        for m in old_messages[-20:]:
            role = m.get("role", "?")
            _raw = str(m.get("content", ""))
            # 方案⑥: 摘要分档 — role=tool 且原文 >800 字符的高价值条目提到 400 字,
            # 普通条目维持 150。旧版每条统一 150 字, 早期大段搜索/文件内容摘要后 LLM 看不到。
            _is_high_value_tool = (
                role == "tool"
                and len(_raw) > 800
                and m.get("name", "")
                in {
                    "read_file",
                    "fetch_url",
                    "execute_shell",
                    "web_search",
                    "websearch",
                    "webfetch",
                    "bash",
                    "shell",
                    "execute_python",
                }
            )
            content = _raw[:400] if _is_high_value_tool else _raw[:150]
            if role == "tool":
                name = m.get("name", "?")
                lines.append(f"[{role}:{name}] {content}")
            elif role == "assistant":
                tc = m.get("tool_calls", [])
                tools = ",".join(t.get("function", {}).get("name", "") for t in tc[:3])
                lines.append(f"[{role}] called: {tools}")
            else:
                lines.append(f"[{role}] {content}")
        if not lines:
            return ""
        try:
            from core.engine.llm_backend import get_llm_router

            router = get_llm_router()
            if router and router.is_available():
                resp = await asyncio.wait_for(
                    router.simple_chat(
                        "将以下对话记录压缩为简短摘要（每个层级一行）：\n"
                        "1. 任务名称：用一句话概括要做什么\n"
                        "2. 关键操作：列出调用了哪些工具，做了什么\n"
                        "3. 产出结果：最终完成了什么或失败原因\n"
                        "4. 待办事项：还有什么没做\n\n" + "\n".join(lines[:30]),
                        temperature=0.1,
                        max_tokens=200,
                    ),
                    # 旧值 8.0s < Agnes 实测中位延迟 14s → 每次都超时, 摘要永远是降级文本
                    timeout=30.0,
                )
                return str(resp).strip() if resp else ""
        except Exception:
            pass
        return "\n".join(lines[:8])


# ═══════════════════════════════════════════════════════════════════
# 链构建与运行
# ═══════════════════════════════════════════════════════════════════


def build_default_chain() -> MiddlewareChain:
    """构建默认中间件链（内部调用 build_configured_chain 的默认配置）"""
    return build_configured_chain()


def build_configured_chain(
    loop_detection: bool = True,
    clarification: bool = True,
    reasoning: bool = True,
    todo: bool = True,
    tool_interception: bool = True,
    reflection: bool = True,
    kepa: bool = True,
    memory: bool = True,
    compaction: bool = True,
    loop_warn: int = 3,
    loop_hard: int = 5,
) -> MiddlewareChain:
    """可配置的中间件链构建器 (ReActDepth 已内联进 run_react 循环)"""
    chain = MiddlewareChain()
    from .memory_middleware import MemoryMiddleware
    from .middlewares import (
        ClarificationMiddleware,
        CompactionMiddleware,
        DecisionPointMiddleware,
        KEPAMiddleware,
        LoopDetectionMiddleware,
        ParallelBatchingMiddleware,
        ReasoningMiddleware,
        ReflectionMiddleware,
        TodoMiddleware,
        ToolInterceptionMiddleware,
    )

    if todo:
        chain.add(TodoMiddleware())
    if memory:
        chain.add(MemoryMiddleware())
    if compaction:
        chain.add(CompactionMiddleware())
    if loop_detection:
        chain.add(
            LoopDetectionMiddleware(warn_threshold=loop_warn, hard_limit=loop_hard)
        )
    # 2026-10-20: 并行合批引导 — 连续单工具探查 → 注入"合并到同一轮并行发出"指令。
    # 只引导不拦截; 放在循环检测之后, forced_instructions 追加不覆盖。
    chain.add(ParallelBatchingMiddleware())
    # 2026-11-06: 决策点「方案选择」指令注入 (工具连续失败 ≥2 → 要求 LLM 给编号方案,
    # 产出走既有澄清弹窗链路); 放循环检测之后 (消费其 consecutive_failures 统计)。
    chain.add(DecisionPointMiddleware())
    if clarification:
        chain.add(ClarificationMiddleware())
    if reasoning:
        chain.add(ReasoningMiddleware())
    if tool_interception:
        chain.add(ToolInterceptionMiddleware())
    if kepa:
        chain.add(KEPAMiddleware())
    chain.add(ReActCoreMiddleware())
    if reflection:
        chain.add(ReflectionMiddleware())
    return chain


# ════════════════════════════════════════════════════════════════
# LLM 全后端不可用 → 有界退避重试 (对标 OpenCode packages/core/src/model-retry.ts)
# ════════════════════════════════════════════════════════════════
# OpenCode 语义: 可重试错误不立刻放弃, 指数退避后自动重发 (默认 10 次), 并发出
# RetryScheduled 事件让用户看见"在等第 N 次重试"。小雷原来的语义是: 全后端失败
# → 后端返回 [LLM_MOCK] 占位 → 子代理第 0 轮 exit_reason=llm_error 立即判死。
# 这里补"等一等再试"的最小闭环, 仍保留有界上限 (默认 3 次, 总等待 35s), 避免
# 欠费/断网场景无限挂住主循环。
#
# env:
#   XIAOLEI_LLM_RECOVERY_RETRIES  重试次数 (默认 3, 0 = 关闭恢复)
#   XIAOLEI_LLM_RECOVERY_WAIT     首次等待秒数 (默认 5.0, 之后指数翻倍 → 5/10/20s)
def _llm_recovery_max_retries() -> int:
    _raw = os.environ.get("XIAOLEI_LLM_RECOVERY_RETRIES")
    if _raw is None:
        # 测试封闭宇宙 (conftest 的 XIAOLEI_TEST_MODE=1) 默认不真等: 需要验证
        # "退避重试"行为的测试显式设 XIAOLEI_LLM_RECOVERY_RETRIES/WAIT。
        if os.environ.get("XIAOLEI_TEST_MODE") == "1":
            return 0
        return 3
    try:
        return max(0, int(_raw))
    except (TypeError, ValueError):
        return 3


def _llm_recovery_base_wait() -> float:
    try:
        return max(0.0, float(os.environ.get("XIAOLEI_LLM_RECOVERY_WAIT", "5.0")))
    except (TypeError, ValueError):
        return 5.0


# 子代理墙钟预算用到这个比例就强推收尾（只推一次）
_SUBAGENT_WRAPUP_RATIO = 0.6


def _budget_wrapup_nudge(ctx, now: Optional[float] = None) -> Optional[str]:
    """墙钟预算 60% → 返回一句"立刻写交付物"的强指令；否则 None（每个 ctx 只触发一次）。

    2026-10-21 根因: 分析型子代理会一直读下去，600s 到点被 hard-timeout 掐死时
    `write_file` 仍是 0 次（e2e4/e2e5/e2e6 连续三场），主代理拿到的"部分结果"里
    没有任何文件可汇总。用预算感知的收尾提示把"读到的结论"落成文件，
    比事后做临终遗言更值钱。只对子代理生效，且不影响主代理。

    2026-10-22 由 0.75 提前到 0.6: mini4 实测子代理 2 轮就读完 26 个文件，0.75×600s
    时只剩 150s，而 Agnes 一次带 26 份文件正文的调用经常 >150s → 强推了也没时间写。
    """
    if not getattr(ctx, "_is_subagent", False):
        return None
    if getattr(ctx, "_budget_wrapup_done", False):
        return None
    budget = getattr(ctx, "_wall_budget_s", None)
    started = getattr(ctx, "_react_started_at", None)
    if not budget or not started:
        return None
    _now = now if now is not None else time.time()
    try:
        used = float(_now) - float(started)
        _pct = used / float(budget)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if _pct < _SUBAGENT_WRAPUP_RATIO:
        return None
    try:
        ctx._budget_wrapup_done = True
    except Exception:
        pass
    if _agent_cannot_write(ctx):
        # 只读 agent（explore/analyze）+ 任务要求文件交付物: 让它在剩余预算里把
        # 正文写完整，别去调一个被禁用的 write_file（mini6 就是这样烧到硬超时）。
        return (
            f"⏳ 时间预算已用 {int(_pct * 100)}%（{used:.0f}s / {float(budget):.0f}s）："
            "你的 agent 类型不能写文件，请**立刻**把已经确认的结论整段返回在回复正文里"
            "（Markdown，带路径/函数名等具体证据），不要再读新文件、不要再做新的探索；"
            "落盘由系统代笔。结尾用一句话说明还差什么。"
        )
    return (
        f"⏳ 时间预算已用 {int(_pct * 100)}%（{used:.0f}s / {float(budget):.0f}s）："
        "**立刻**用 write_file 把已经确认的结论写成交付物（哪怕不完整），"
        "不要再读新文件、不要再做新的探索；写完后用一句话说明还差什么。"
    )


# 历史摘要的"重算间隔"：旧消息每多这么多条才重算一次（否则复用缓存）。
# 太小 = 每步白烧一次 LLM；太大 = 摘要过时。6 条 ≈ 3 步。
_HIST_SUMMARY_REFRESH_EVERY = 6


async def _cached_history_summary(ctx, old_messages, summarize):
    """历史摘要缓存 — 同一批旧消息不重复烧 LLM。

    2026-10-21 现场（probe_caller.log）：子代理从第 9 步起**每次** LLM 调用前都会
    调 `_summarize_history(_old)`，而它内部 LLM 超时写死 8s（< Agnes 14s 中位延迟）
    → 每步稳定浪费 8.01s 和一次请求，拿回的还只是降级文本。
    按"旧消息条数"缓存后，一批消息只摘要一次。
    """
    _n = len(old_messages)
    _cache = getattr(ctx, "_hist_summary_cache", None)
    if _cache:
        _cached_n, _cached_text = _cache
        if _n < _cached_n + _HIST_SUMMARY_REFRESH_EVERY:
            return _cached_text
    _text = await summarize(old_messages)
    try:
        ctx._hist_summary_cache = (_n, _text)
    except Exception:
        pass
    return _text


def _goal_round_plan_hint(ctx) -> str:
    """ "当前步骤"提示 — plan 可能为 None (纯 ReAct 模式)。

    2026-10-21 根因修复: 旧实现直接在 f-string 里
    `next((s.description for s in ctx.plan ...))`, 而子代理是**纯 ReAct 无 plan**
    (ctx.plan is None) → `TypeError: 'NoneType' object is not iterable`,
    在"模型声明完成但没写交付物 → 注入续轮指令"这条路径上直接崩, spawn 记成
    "子代理异常", 断点里只有 rounds=1 (e2e3 + probe_spawn 各现一次)。
    """
    if not getattr(ctx, "plan", None):
        return "无"
    try:
        hint = next(
            (
                str(getattr(s, "description", ""))[:60]
                for s in ctx.plan
                if getattr(s, "status", "") == "pending"
            ),
            "无",
        )
        _dc = getattr(ctx, "_done_count", None)
        if _dc is not None:
            _dc = int(_dc or 0)
            if 0 <= _dc < len(ctx.plan):
                _d = str(getattr(ctx.plan[_dc], "description", ""))[:60]
                if _d and _d not in hint:  # 避免与 pending 步骤重复
                    hint = f"{hint}; {_d}"
        return hint
    except Exception:
        return "无"


def _is_mock_reply(reply: Any) -> bool:
    """是否为后端"全候选失败"的兜底占位响应。

    chat_stream_compat 会把 LLMResponse 序列化成 str, is_mock 属性可能丢失,
    因此属性/前缀双判 (前缀判定是既有语义, 勿删)。
    """
    if getattr(reply, "is_mock", False):
        return True
    return str(reply).lstrip().startswith("[LLM_MOCK]")


async def _await_llm_recovery(router, messages, ctx) -> Optional[str]:
    """mock 响应后的有界退避重试 — 等到真实回复则返回它, 否则 None。

    只有"拿到真实回复"才算恢复成功; 仍为 mock / 抛异常都继续等下一次, 次数耗尽
    交给调用方决定收尾语义 (主代理 llm_error / 子代理 llm_unavailable_suspended)。
    """
    _max = _llm_recovery_max_retries()
    if _max <= 0:
        return None
    from core.engine.llm_backend import default_call_timeout

    _base = _llm_recovery_base_wait()
    for _i in range(_max):
        _delay = _base * (2**_i)
        # 可见的等待 (OpenCode RetryScheduled 事件的对应物): 用户能看出"在等", 不是卡死。
        print(
            f"    \033[33m⏳ LLM 暂不可用，{_delay:.0f}s 后重试（{_i + 1}/{_max}）\033[0m",
            flush=True,
        )
        logger.warning(
            f"LLM 全后端不可用, {_delay:.1f}s 后第 {_i + 1}/{_max} 次恢复重试"
        )
        await asyncio.sleep(_delay)
        if getattr(ctx, "_is_subagent", False):
            # 等待期间刷新活动戳: 否则子代理 idle 看门狗把"在等 LLM 恢复"误判成卡死。
            _touch_agent_activity(ctx)
        messages = _repair_tool_call_history(messages)
        from core.engine.llm_backend import adjust_params_for_model

        _model_name_r = getattr(router, "get_model", lambda: None)() or ""
        # P0-7 遗留修: 重试环里模型名可能换了 (failover) → 每轮同步 ctx.last_model
        ctx.last_model = _model_name_r
        _adj_temp_r, _adj_max_tok_r = adjust_params_for_model(
            _model_name_r, temperature=0.7, max_tokens=32768
        )
        _task = asyncio.create_task(
            router.chat_stream_compat(
                messages,
                temperature=_adj_temp_r,
                max_tokens=_adj_max_tok_r,
                tools=ctx.tool_defs if ctx.tool_defs else None,
            )
        )
        try:
            # 恢复重试单次上限收紧到 60s: 这是"补救"不是主路径, 不该再烧满整轮预算。
            _reply = await asyncio.wait_for(
                _task, timeout=min(default_call_timeout(), 60.0)
            )
        except asyncio.CancelledError:
            _task.cancel()
            raise
        except Exception as _e:
            if not _task.done():
                _task.cancel()
            logger.warning(f"LLM 恢复重试第 {_i + 1} 次失败: {_e}")
            continue
        _reply = str(_reply) if _reply else ""
        if _reply and not _is_mock_reply(_reply):
            return _reply
    return None


# A1 收尾裁决: success 必须与 exit_reason 一致 — 失败类收尾 (空转/拒收/超时) 常带
# 总结性 final_answer, 只看答案文本会把中断当成功报给下游 (spawn/api/cli)。
# 完成类 (plan_completed/completed_with_answer/deliverable_complete/
# subagent_deliverable_complete 等) 不在本集合 → 自动判 True。
# 不复用 task_continuation._COMPLETED_EXIT_REASONS: 其缺 subagent_deliverable_complete。
_FAILURE_EXIT_REASONS = frozenset(
    {
        "agent_declared_blocked",
        "missing_deliverable",
        "production_gate_no_deliverable",
        "data_reference_missing",
        "user_aborted",
        "interrupted_by_agent",
        # 2026-10-27 (环境即记忆): 未捕获异常退出 — 进程崩了但痕迹已落盘, success 必须是 False
        "crashed",
        "llm_timeout",
        "llm_error",
        # 2026-10-20: 子代理 LLM 全后端不可用 → 挂起 (不是逻辑失败, 但 success 仍判 False;
        # spawn.py 据 reason 落 _llm_suspended partial, 主代理可续接/重派)
        "llm_unavailable_suspended",
        "llm_empty_response",
        "subagent_idle_timeout",
        # W1 (2026-10-08): 子代理首调 LLM 60s 卡死 fail-fast — 失败类收尾, success 恒 False,
        # spawn.py 据此设 state=error + 结构化标记, 主代理切批量读 fallback。
        "subagent_first_call_stall",
        "idle_round_limit",
        "no_progress_8_rounds",
        "loop_detected",
        "round_limit",
        # 2026-11-27 规划模式白名单: 规划模式收尾未写进 plans 目录计划文件 → 非完成类,
        # success=False 且 -c 可续接 (与 completion_contract_unmet 同款失败类)。
        "plan_not_written",
        # 2026-10-23 真实评测: 任务明说必需文件/测试，或主代理直接汇总子代理结论
        # 未做独立抽查 → 不能报 success=True。
        "completion_contract_unmet",
        "subagent_verification_missing",
        # 2026-11-09 收尾兜底: 验证器/自测证据门「预算用尽仍红」时, react_core 收尾段
        # 会改写出这些 reason (见「验证证据门收尾兜底」块) —— 它们语义上就是
        # "不许报成功"，必须进失败类，否则 success=True 会把失败收回成完成。
        # 注意: 「催 1 次模型就修绿」的正常完成路径 exit_reason 不落在这里, 不受影响。
        "verification_failed",
        "verification_claim_unbacked",
        "verification_stale",
        "verification_selftest_failed",
        "verification_html_not_runnable",
    }
)


def _repair_tool_call_history(messages: list) -> list:
    """让 assistant(tool_calls) 与 role=tool 响应严格连续（OpenAI/DeepSeek 协议）。

    2026-10-23 真实评测现场：一轮并行两个 `write_file`，代码每处理完一个就插一条
    user 系统观察，形成 `assistant(tool_calls=[A,B]) → tool A → user → tool B`，
    DeepSeek 直接 400:
    "An assistant message with 'tool_calls' must be followed by tool messages
     responding to each 'tool_call_id'. (insufficient tool messages following
     tool_calls message)"。

    根因已在 `on_tool_invoke` 用 deferred 队列修掉；这里再做一道**收尾兜底**：
      · 同一 assistant 的 tool 消息提前/夹在 user 消息中间 → 重排到 assistant 后；
      · 缺失的 tool_call_id → 补一条明确的占位 tool 消息（不伪造成功）；
      · 孤儿 tool 消息（id 不在前一条 assistant）→ 丢弃，避免下一轮再 400。
    永不抛；无异常时返回原列表（仅浅拷贝容器）。
    """
    try:
        if not isinstance(messages, list) or not messages:
            return messages
        out: list = []
        i = 0
        repaired = False
        while i < len(messages):
            msg = messages[i]
            out.append(msg)
            i += 1
            if not (
                isinstance(msg, dict)
                and msg.get("role") == "assistant"
                and msg.get("tool_calls")
            ):
                continue
            ids: list = []
            names: Dict[str, str] = {}
            _used_ids: set = set()
            for _idx, tc in enumerate(msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                _id = str(tc.get("id") or "")
                if not _id or _id in _used_ids:
                    _base = _id or f"call_repair_{i}_{_idx}"
                    _id = _base
                    _suffix = 1
                    while _id in _used_ids:
                        _id = f"{_base}_{_suffix}"
                        _suffix += 1
                    tc["id"] = _id
                    repaired = True
                _used_ids.add(_id)
                ids.append(_id)
                names[_id] = str(((tc.get("function") or {}).get("name") or ""))
            if not ids:
                continue
            by_id: Dict[str, dict] = {}
            deferred: list = []
            j = i
            while j < len(messages):
                nxt = messages[j]
                if isinstance(nxt, dict) and nxt.get("role") == "assistant":
                    break
                if isinstance(nxt, dict) and nxt.get("role") == "tool":
                    _tid = str(nxt.get("tool_call_id") or "")
                    if _tid in ids:
                        if _tid in by_id:
                            repaired = True  # 重复响应只保留第一条
                        else:
                            by_id[_tid] = nxt
                    else:
                        repaired = True  # 孤儿 tool 消息
                    j += 1
                    continue
                deferred.append(nxt)
                j += 1
            for _id in ids:
                if _id in by_id:
                    out.append(by_id[_id])
                else:
                    repaired = True
                    out.append(
                        {
                            "role": "tool",
                            "tool_call_id": _id,
                            "name": names.get(_id, ""),
                            "content": (
                                "[系统修复] 该工具调用没有产生结果（可能被中断/压缩）。"
                                "请基于已有信息继续；确需结果时重新调用该工具。"
                            ),
                        }
                    )
            out.extend(deferred)
            i = j
        if repaired:
            logger.warning("工具调用历史已修复：补齐/重排 role=tool 响应，避免 API 400")
        return out
    except Exception as _e:
        logger.debug(f"工具调用历史修复跳过: {_e}")
        return messages


def _result_success(final_answer, exit_reason) -> bool:
    """run_react 返回块 success 的单一裁决 (模块级纯函数): 有答案且非失败类收尾。

    2026-10-15 误杀修正 (cli.py 真实场景): loop_check_force_stop 但 final_answer 非空
    → 视为"中途强制收尾但有产出", success=True。真循环 (无答案) 仍 success=False。
    """
    if not final_answer:
        return False
    if exit_reason in _FAILURE_EXIT_REASONS:
        return False
    if exit_reason.startswith("middleware_kill"):
        return False
    # 循环检测中途收束但已产出答案: 允许 success=True
    if exit_reason == "loop_check_force_stop":
        return True
    # 2026-11-09 验证门收尾兜底: 验证证据门（含自测门/契约门）判失败后改写的
    # verification_* reason 必须算失败，否则会被下面 L5406 的"非失败即成功"收回。
    # 口径与 answer_card._HARD_FAIL_EXITS / orchestrator 失败类一致（含 verification_ 前缀）。
    if exit_reason.startswith("verification_"):
        return False
    # 2026-11-09 AI 质检: 催满 2 次仍不过（quality_check_failed）→ 如实失败。
    if exit_reason == "quality_check_failed":
        return False
    return exit_reason not in _FAILURE_EXIT_REASONS


# P5 (2026-10-27 端到端真机): 可被"提升为完成"的软收尾。
# 现场: JS 工作流的验证节点把结论答得完全正确 (逐字比对通过), 但模型没调
# update_goal(complete), 空转到 idle_round_limit → success=False → JS 桥抛
# 'Error: idle_round_limit' → 节点 failed → 整条编排显示"无结果", 而屏幕上
# 刚刚已经打印了正确答案。`_goal_completed` 早已把"有正文的软收尾"判为完成
# (2026-10-26 修的), 但 `exit_reason` 没跟着改写 → success 裁决与 goal 裁决矛盾。
_SOFT_STOP_PROMOTABLE = ("idle_round_limit", "loop_check_force_stop")


# "要求落盘"的动词 —— 只用于 _promote_soft_stop 的补充放行判据。
# 为什么不直接用 _PRODUCTION_KEYWORDS: 那份词表把裸名词也算了 (「文件」「html」
# 「报告」), 于是"检查文件 X 是否存在"会被判成产出型 → 零交付 → 不许提升。
# 实测 2026-10-27 验证节点就卡在这里 (任务里只有一个 "文件" 名词)。
_TASK_WRITE_VERBS = (
    "写",
    "编写",
    "撰写",
    "创建",
    "新建",
    "生成",
    "保存",
    "输出",
    "导出",
    "制作",
    "做出",
    "做一个",
    "做一份",
    "实现",
    "画出",
    "构建",
    # 编辑类动词同样是"要动文件"的意思 —— 少了这一组, "把 README 标题改一下"
    # 这种任务在零交付时会被当成"正文即交付"放行 = 假完成 (2026-10-27 复核)。
    "改",
    "修改",
    "编辑",
    "替换",
    "添加",
    "加上",
    "插入",
    "删除",
    "删掉",
    "更新",
    "调整",
    "补充",
    "重命名",
    "移动",
    "合并",
    "拆分",
    "重构",
    "write",
    "create",
    "generate",
    "save",
    "export",
    "produce",
    "implement",
    "build",
    "make a",
    "make an",
    "edit",
    "modify",
    "update",
    "replace",
    "add",
    "insert",
    "remove",
    "delete",
    "rename",
    "refactor",
    "move",
    "merge",
)


def _task_demands_write(ctx) -> bool:
    """任务是否明确要求产出文件 (看动词, 不看裸名词)。纯函数, 异常返回 True(保守)。

    2026-10-28: 必须走 `_classification_task` —— 子代理的 `task_description` 是
    persona 拼接体, 里面自带 "Writing code, creating files" → 任何子代理任务都被
    判成"要求写文件" → 有正文也不许提升完成 (真机 /task "只回答一个字：好")。
    """
    try:
        task = _classification_task(ctx).lower()
        # 2026-11-11: 「不要改写/别改」否定语境下的动词不算要求落盘 (单一来源助手, 词表不内联)。
        return _any_occurrence_unnegated(task, _TASK_WRITE_VERBS)
    except Exception:
        return True


def _promote_soft_stop(exit_reason: str, final_answer: str, ctx=None) -> str:
    """有正文的软收尾 → 完成类 reason (纯函数, 便于守卫直接断言)。

    复用 `_goal_completed` 的裁决 —— 它已编码两条护栏:
      · 产出型任务零交付 → 不算完成 (idle 的 final_answer 可能是收尾兜底总结)
      · 分析型任务零交付 → 不算完成 (停在提纲不是做完)
    不满足护栏一律原样返回, 不改任何现有失败语义。

    2026-11-12 (E2E 暴露): **验证器证据门 issue 在场时一律不提升** —— 红验证器是
    归因，「模型贴了红输出但声称修不好」的正文不等于任务做完。提升会把
    idle_round_limit 洗成 completed_with_answer (假完成)，与 2026-11-11「弹窗态
    (_verification_blocked) 不许提升」同口径, 但覆盖面更广: 预算未耗尽的 nudge 态
    (LLM 续轮里定稿了正文) 同样不许洗白。判定走 verify_claim.verification_issue
    单一来源 (硬类 failed/stale_failure/unbacked_claim/selftest_*/html_* 全拦),
    软类 issue 本就不该拦提升 (stale 只轻推一次)。

    补充放行 (2026-10-27 真机): 任务里**没有写入动词**、也不是分析型时,
    正文就是交付物 —— 覆盖"检查文件 X 是否存在并确认内容"这类被裸名词
    「文件」误判成产出型的验证任务。
    """
    _er = str(exit_reason or "")
    if _er not in _SOFT_STOP_PROMOTABLE:
        return exit_reason
    if not str(final_answer or "").strip():
        return exit_reason
    # 合成答案 (LLM 总结 / 单条工具输出 / 机械交代) 不算"模型给的正文":
    # 那几条兜底只保证"屏幕上一定有话可说", 从不代表任务做完。
    if getattr(ctx, "_final_answer_synthetic", False):
        return exit_reason
    # 2026-11-12: 验证门 issue 在场 (硬类: failed/stale_failure/unbacked_claim/
    # selftest_*/html_*) → 不提升 (红验证器归因不许被洗白)。
    # 2026-11-21 P0-A 收口: 旧注释「软类 issue 本来就不拦提升」对 kind=unbacked_claim
    # 的 severity=soft 档并不成立 (kind 元组含它, 只看 kind 不看 severity) →
    # 软档放行提升 (AGENTS.md soft 口径「轻推 1 次, 再不改放行并打标记」), 硬类照拦。
    try:
        from core.multi_agent_v2.agents.verify_claim import verification_issue

        _v_issue = verification_issue(ctx, "") if ctx is not None else None
        if (
            _v_issue
            and str(_v_issue.get("kind") or "")
            in (
                "failed",
                "stale_failure",
                "unbacked_claim",
                "selftest_not_run",
                "selftest_failed",
                "selftest_stale",
                "html_element_mismatch",
                "html_entry_mismatch",
            )
            and str(_v_issue.get("severity") or "hard") != "soft"
        ):
            # 红验证器 / 无支撑声称 → 提升洗白归因, 原样返回 (由收尾兜底按
            # 预算口径决定是否压回 verification_*)。
            return exit_reason
    except Exception:
        pass
    try:
        # 第一道: `_goal_completed` 的两条护栏(产出型零交付 / 分析型零交付)。
        # 它误放行的情形是"任务被裸名词『文件』误判成产出型, 但其实是验证/问答"
        # —— 比如 "检查文件 X 是否存在" 会被 _PRODUCTION_KEYWORDS 里的『文件』命中,
        # 而 demands_write 没写动词。下面第二道再补上这个口子。
        #
        # 注意: 任务真做了改动(write_file/edit_file 成功)时, 要真做才算完成,
        # 这条不拦 —— 拦的是"要动文件但一个字节没动"。
        _wrote_file = (
            any(
                (r or {}).get("success")
                and (
                    ((r or {}).get("tool_call") or {}).get("name")
                    in ("write_file", "edit_file")
                )
                for r in (getattr(ctx, "tool_results", None) or [])
            )
            if ctx is not None
            else False
        )
        _goal_ok = _goal_completed(_er, final_answer, ctx)
        if (
            _goal_ok
            and ctx is not None
            and _task_demands_write(ctx)
            and not _wrote_file
        ):
            # 任务明确要求动文件(编辑/refactor/写/生成等)但零交付 → 正文≠完成, 不提升。
            _goal_ok = False
        if _goal_ok:
            return "completed_with_answer"
        # 第二道: _goal_completed 因误判(裸名词『文件』)而拒绝、但任务没有写动词、
        # 也不是分析型 → 正文即交付, 放行。
        if (
            ctx is not None
            and not _task_is_analytic(ctx)
            and not _task_demands_write(ctx)
        ):
            return "completed_with_answer"
    except Exception:
        pass
    return exit_reason


def _goal_completed(exit_reason: str, final_answer: str, ctx=None) -> bool:
    er = str(exit_reason or "")
    if er in (
        "plan_completed",
        "completed_with_answer",
        "agent_declared_complete",
        "deliverable_complete",
    ):
        # 2026-12-17 (oil-pipe session 9c50ab1e): completed_with_answer /
        # agent_declared_complete 这两类「口头完成」常被拿来收尾**没做完**的 todo —
        # 现场进度 0/4 却 exit=completed_with_answer, 旧逻辑无条件下 True →
        # turn_summary 盖 ✅ → 下一轮 agent 看到「前置全已完成 + 禁止重做」
        # 就又回顾+承诺+收工, 用户每催一次循环一次。这两类必须看实际 todo:
        # 还有 pending 项 → 判未完成（落断点 / 可续接 / 便签标 ❌）。
        # plan_completed 的 todos 是计划清单、deliverable_complete 已有实物, 不动。
        if er in ("completed_with_answer", "agent_declared_complete") and ctx is not None:
            if not getattr(ctx, "plan_only_mode", False):
                _todos = getattr(ctx, "active_todos", None) or []
                if any(
                    str(_t.get("status", "pending") or "pending").strip().lower()
                    not in ("completed", "done")
                    for _t in _todos if isinstance(_t, dict)
                ):
                    return False
        # 2026-12-17 checkpoint-truth: 客观账本对账（开关开时）。口头完成类
        # 若 final_answer 声称「9200 ✅」但无跑绿的真实探活回执 → 谎报拦截,
        # 不认完成。agent 自述只作触发, 结论由客观事实给出。纯问答/无具体声称
        # 不误伤（reconcile_claim 在无声称时返回 mismatch=False）。
        if er in ("completed_with_answer", "agent_declared_complete") and ctx is not None:
            try:
                from core.memory import fact_ledger as _fl_goal
                if _fl_goal.enabled():
                    _ledger = _fl_goal.current(ctx)
                    if isinstance(_ledger, dict):
                        _matches, _mismatch, _reasons = _fl_goal.reconcile_claim(
                            _ledger, final_answer
                        )
                        if _mismatch:
                            try:
                                ctx._claim_mismatch = True
                                # 2026-12-18 P0-A: 判词留存在 ctx，供 goal_continue
                                # 弹窗 / 续跑指令消费（旧版只进 logger，用户看不到"哪条没通过"）
                                ctx._claim_mismatch_reasons = list(_reasons)
                            except Exception:
                                pass
                            logger.warning(
                                "checkpoint-truth: 谎报拦截(完成声明不认): %s",
                                "; ".join(_reasons)[:200],
                            )
                            return False
            except Exception:
                pass
        return True
    # 软收尾但已给出正文 = 事做完了（对齐 _result_success 的 loop_check_force_stop 豁免）
    if (
        er in ("idle_round_limit", "loop_check_force_stop")
        and str(final_answer or "").strip()
    ):
        if ctx is not None:
            try:
                # 2026-11-30 10e5011d: 还有没做完的 todo → 是"做到一半", 不是"已完成"。
                # 旧逻辑只看 write_file 是否成功过 → 3/7 todo 却判 completed, 判定被写进
                # 便签"状态: 已完成" → 下一 run 开场没地图重读打转。先于 prod 门短路。
                _todos = getattr(ctx, "active_todos", None) or []
                if any(
                    str(_t.get("status", "pending") or "pending").strip().lower()
                    not in ("completed", "done")
                    for _t in _todos if isinstance(_t, dict)
                ):
                    return False
                _prod, _deliv, _q = _production_gate(ctx)
                # 要文件却一个字节没写 → 没做完（问句收尾另有 prodgate 兜底）
                if _prod and not _deliv:
                    return False
                # 2026-10-26: 分析型任务"停在提纲"也落断点 — 用户让它做到一半切走,
                # 没有 write_file (分析型本来不产文件), 旧逻辑误判"已完成" → 没落快照
                # → 下次 -c 接不到。判据: 任务含分析类动词 且 零交付 → 未完成。
                if not _deliv and _task_is_analytic(ctx):
                    return False
            except Exception:
                pass
        return True
    return False


def _strip_folded_conversation_block(task_description: str) -> str:
    """剥离 <之前的对话>...</之前的对话> 包裹块，返回块后的实际任务文本。

    run_react 的 task_description 可能在开头拼了 turn_context.build_prior_block()
    构造的 <之前的对话> 块（旧会话折叠历史）。取该块之后的内容作为实际任务标签；
    若块后无实际任务内容，返回原文（由调用方负责兜底）。
    """
    t = str(task_description or "")
    end_marker = "</之前的对话>"
    idx = t.find(end_marker)
    if idx < 0:
        return t
    after = t[idx + len(end_marker) :].strip()
    # 剥离紧跟的「（以上是之前的对话，不再是本次任务。...）" 说明句，
    # 取说明句之后的真实任务文本
    note_start = after.find("（以上")
    if note_start >= 0:
        note_end = after.find("）", note_start)
        if note_end >= 0:
            after = after[note_end + 1 :].strip()
    return after if after else t


def _continuation_task_label(task_description: str) -> str:
    """从 task_description 里取「给用户看的原任务短标签」— 只取用户原话，不取脚手架。

    2026-11-22 用户现场: 规划模式下每个任务收尾都弹「是否继续执行 ...」，但 label
    显示成 `<当前任务>\\n验证未通过（3 次催改后仍红）...` —— 验证续跑把修复指令当成
    新 request，经 _task_description_with_prior 包进 <当前任务> 块；旧 label 逻辑
    (`_strip_folded_conversation_block` + `_strip_resume_suffix` + `[:40]`) 只剥
    <之前的对话> 块，没剥 <当前任务> 与验证修复指令，于是把脚手架截出来给用户看。

    本函数（选择优先级）：
      1. <当前任务> 块内是用户原话 → 用它；是验证续跑修复指令（"验证未通过"/
         "上次失败原因"/"只补缺的"/"补齐证据"/"修完重跑验证器"）→ 不信它；
      2. 折叠块后（<之前的对话> 变体，含「（已折叠，旧任务降级为事实描述）」）
         的实际任务文本（剥掉「开工前强制」便签/说明句等脚手架行）；
      3. 折叠块里最后一条 `## 任务: ...`（用户原任务短标签，
         turn_summary.build_summary_fold_block 写入），再退到
         `<摘要点之后的新消息>` 里最后一条 `你: ...` 短标签；
      4. 全部取不到 → 空串（调用方不挂弹窗），**绝不把折叠块标记行、脚手架
         或无闭合截断块当任务名显示**；
      5. 单行化（换行/空白塌成空格）+ 超 40 字截断带省略号（不显示半截话）。

    2026-12-09 现场（goal 14cef7081）：折叠块被截断无闭合标记 / goal store 重注入
    纯折叠块时，旧逻辑 `_strip_folded_conversation_block` 回退返回全文 → label
    变成 `<之前的对话（已折叠...）> # 本回合摘要（turn_sum...` 标记行垃圾，且该
    垃圾 label 经「继续执行」重新注入下一轮请求，循环自我传播。

    普通任务（无折叠块、无脚手架）：取原文单行化 + 40 字省略号截断。
    """
    import re as _re

    raw = str(task_description or "")

    # 2026-12-14: agent 自己的反问 / 对 agent 的抱怨句式（"你"指 agent 或用户，
    # 都是"追问/评价"而非可执行任务）。续接时被伪装成 user 消息写进
    # <当前任务>/## 任务:/你: 三处，再经「继续执行」自我传播——12-14 现场
    # goal 312e0e99 / 7107729e 已实锤（label 依次是「那你打算怎么办？接下来。」
    # 与「不是，你怎么又死了」，都与真实任务 uni-lab/oil-pipe 无关）。
    _NON_TASK_RE = _re.compile(
        r"^(那你打算|你打算怎么办|你打算怎么|你打算如何|你想怎么办|你准备怎么办"
        r"|那接下来|接下来你想|接下来怎么办|接下来如何|接下来打算"
        r"|要不要我|是否要我|是否继续|要不要继续|你还想|还需要我|还有什么想"
        r"|不是[，,].*你|你怎么又|你怎么不|你为什么|你为啥|你怎么搞)"
    )
    _CONTINUE_SUFFIX_RE = _re.compile(r"（用户确认继续[^）]*）")

    def _strip_continue_suffix(s: str) -> str:
        return _CONTINUE_SUFFIX_RE.sub("", s).strip()

    def _is_agent_reflexive_q(s: str) -> bool:
        return bool(_NON_TASK_RE.match(_strip_continue_suffix(s.strip())))

    def _is_scaffold(line: str) -> bool:
        s = line.strip()
        if _is_agent_reflexive_q(s):
            return True
        return s.startswith(
            (
                "验证未通过（",
                "上次失败原因：",
                "上次失败原因:",
                "用户补充指示：",
                "用户补充指示:",
                "只补缺的",
                "补齐证据（",
                "修完重跑验证器",
                # 2026-12-09 弹窗标记行现场: turn_summary「开工前强制」便签
                # （bold 指令行）是系统脚手架，不是用户原话
                "开工前强制",
                "**",
            )
        )

    # 取 <当前任务> 块内文本（未闭合时取到末尾）；无块 → 空串
    i = raw.find("<当前任务>")
    m = _re.search(r"<当前任务>\s*(.*?)\s*</当前任务>", raw, _re.S)
    if m:
        current = m.group(1).strip()
    else:
        current = raw[i + len("<当前任务>") :].strip() if i >= 0 else ""

    # 折叠块之后的「实际任务」。
    # 2026-12-09 现场修复: 折叠块被截断无闭合标记、或块后根本没有任务文本
    # （goal store 重注入纯折叠块）时, _strip_folded_conversation_block 会回退
    # 返回原文 — 这种情况必须当成「块后无任务」, 绝不把折叠块自身的标记行
    # （<之前的对话（已折叠...）>）当任务名。
    _has_fold = raw.find("<之前的对话") >= 0
    if _has_fold:
        _after = _strip_folded_conversation_block(raw).strip()
        if _after == raw.strip() or _after.startswith("<之前的对话"):
            _after = ""
        # 块后紧跟 <当前任务>... 包装 → 取块内文本
        if _after.startswith("<当前任务>"):
            _after = current
        after_fold = _after
    else:
        after_fold = raw.strip()

    # 残余文本里丢掉脚手架行（<当前任务> 标签行 / 「（以上...）」说明 / 开工便签 /
    # 验证修复指令）— label 只取用户原话。
    def _drop_scaffold(text: str) -> str:
        kept = [
            ln.strip()
            for ln in text.splitlines()
            if ln.strip()
            and not _is_scaffold(ln)
            and not ln.strip().startswith(("（以上", "<当前任务>", "</当前任务>"))
        ]
        return " ".join(kept).strip()

    current_clean = _drop_scaffold(current) if current else ""
    after_clean = _drop_scaffold(after_fold) if after_fold else ""

    # 折叠块里的用户原任务短标签：取最后一条（最近的活跃任务）。
    # 2026-12-14: 自我传播会把反问句也写成 `## 任务:`（第二轮 goal 7107729e
    # 里已有「## 任务: 那你打算怎么办？接下来。」），必须先剔除非任务行再取。
    candidates = [
        _strip_continue_suffix(c).strip()
        for c in _re.findall(r"^##\s*任务[:：]\s*(.+)$", raw, _re.M)
        if _strip_continue_suffix(c).strip() and not _is_agent_reflexive_q(c)
    ]
    orig_label = candidates[-1] if candidates else ""

    # <摘要点之后的新消息> 里最后一条 `你:` 短标签（不含脚手架、非省略占位）
    if not orig_label:
        you = [x.strip() for x in _re.findall(r"^你[:：]\s*(.+)$", raw, _re.M)]
        you = [x for x in you if x and not _is_scaffold(x) and "已降级为标签" not in x]
        orig_label = you[-1] if you else ""

    # 优先级: 本轮实际任务（<当前任务> 块 / 折叠块后文本）→ 折叠块里的原任务
    # 短标签 → 空串。纯脚手架永不进 label（绝不把修复指令/标记行当任务名）。
    # 2026-12-14: 若 `<当前任务>` 块内是反问/抱怨（自我传播污染），折叠块后的
    # 文本同属对话历史、也不可信 → 直接回退到折叠块 `## 任务:` 的真实原任务。
    _current_polluted = bool(current) and _is_agent_reflexive_q(current)
    base = orig_label if _current_polluted else (current_clean or after_clean or orig_label)
    base = _strip_continue_suffix(base)

    # 单行化 + 40 字截断带省略号（弹窗不显示没有结尾的半截话）
    s = " ".join(str(base).split())
    if len(s) > 40:
        s = s[:39] + "…"
    return s


def _mount_quality_check_confirm(ctx, _exit: str) -> bool:
    """2026-12-10: 质检门耗尽收尾 → 挂带判词的「继续修复/收手/放行」弹窗（出口补挂）。

    现场根因（用户「触发质检过后弹窗还是有问题」）: 门 4 (`_quality_agent_gate`)
    耗尽时只置 `exit_reason=quality_check_failed` + `interrupted=True`，**不挂弹窗、
    不置 `_verification_blocked`** —— 出口流程于是落到通用的 goal-continue「任务未完成
    是否继续执行?」弹窗（40 字截断的任务 label、判词全丢），用户选了「继续执行」后
    盲跑重做 → 质检再 FAIL → 弹窗死循环。会话内 `_audit_answer_quality` 首次耗尽
    会挂自己的质检弹窗（+ `_verification_blocked=True`），但门 4 先耗尽的路径漏挂。

    本函数在出口把漏挂补上（与 `_audit_answer_quality` L9684 弹窗同款三选项，判词经
    「继续修复质检」项 description 带进 CLI 验证门分支的 `_verification_followup`
    「上次失败原因」槽 —— 对齐用户拍板「万一质检发现问题，直接告诉他问题是什么，
    然后让他自己去修」）。挂上后 `_verification_blocked=True`，
    `_mount_goal_continue_confirm` 的 `not _verification_blocked` 判据自动抑制通用
    goal-continue 弹窗，不叠第二个。

    判据（全部满足才挂）:
      - 本 run 出口 `exit_reason == "quality_check_failed"`；
      - 主代理（子代理由编排层判生死，不挂）；
      - 尚未挂过验证/质检弹窗（`_verification_blocked` 为 False，不叠第二个）；
      - 续接通道未用过（`_verification_blocked_retries < 1`，与验证门「只给 1 次」
        同红线：第二次质检失败照旧如实失败，防死循环）。

    返回是否挂上（挂上后 CLI 走验证门弹窗分支；收手/取消/放行 → 落普通失败显示，
    goal 仍留盘，后续「继续 / -c」可再接）。
    """
    if _exit != "quality_check_failed":
        return False
    if getattr(ctx, "_is_subagent", False):
        return False
    if getattr(ctx, "_verification_blocked", False):
        return False
    if getattr(ctx, "_verification_blocked_retries", 0) >= 1:
        return False

    from core.multi_agent_v2.agents.clarification_options import (
        PICK_ACTION_ACCEPT_PASS_SPEC,
    )

    # 判词单一来源: 结构化 qc 历史最新条目 → _qc_verdict_detail 明细行（理由/根因/
    # 违反规格/要求修复 全带上，2026-12-10 用户「到底哪里没通过」现场）→
    # last_error 剥前缀兜底 → 泛化文案。
    _items = _norm_qc_history(ctx)
    _detail = _qc_verdict_detail(_items[-1]) if _items else ""
    if not _detail:
        _le = str(getattr(ctx, "last_error", "") or "").strip()
        _detail = re.sub(r"^\s*质检未通过[:：]\s*", "", _le).strip()
    _n = max(int(getattr(ctx, "_quality_agent_retries", 0) or 0), len(_items), 1)

    ctx._verification_blocked = True
    ctx.clarification_options = [
        {
            "label": "放行 spec 缺失（连续 N 轮硬拦仍未通过）",
            "description": "按本轮交付物收尾；标记 spec 未验证，不作完成凭证",
            "action": PICK_ACTION_ACCEPT_PASS_SPEC,
        },
        {
            "label": "继续修复质检",
            "description": (
                f"质检未过: {_detail[:200]}，再给一轮机会"
                if _detail
                else "质检未过（判词缺失），再给一轮机会"
            ),
            "action": "accepted",
        },
        {
            "label": "就此收手",
            "description": "保留改动，任务标记为未完成",
            "action": "rejected",
        },
    ]
    ctx.clarification_question = f"交付验收未通过（质检 {_n} 次催改后仍不过），是否继续？"
    if _detail:
        ctx.last_error = f"质检未通过: {_detail[:200]}"
    logger.warning(
        "质检门耗尽收尾: 挂带判词的「继续修复/收手」弹窗 (抑制通用 goal-continue)"
    )
    return True


# 2026-12-18 checkpoint-unify P0-A: goal_continue 弹窗判词（治"敷衍"）。
# 旧弹窗只有「任务未完成，是否继续执行？」——用户要的是"具体哪一条没通过"。
# 判词单一来源：① 账本对账 reasons（_claim_mismatch_reasons，最高语义）；
# ② exit_reason 人话归因表（仿 _VERIFICATION_BLOCKED_LINES 的 kind→文案表）；
# ③ pending todo 清单（active_todos 未 done 项）。三者拼进 question 尾部 + 选项
# description + 出口 meta，下一轮续跑指令带上"哪条没通过"，不再盲续。
_GOAL_CONTINUE_EXIT_LINES = {
    "no_progress_8_rounds": "连续 8 轮无实质进展",
    "loop_detected": "检测到重复循环",
    "idle_round_limit": "连续多轮空闲未推进",
    "round_limit": "轮次预算耗尽",
    "middleware_kill_round_limit": "轮次上限被系统强制收尾",
    "middleware_kill_idle": "空闲被系统强制收尾",
    "user_aborted": "用户中断",
    "interrupted": "执行被中断",
    "llm_error": "模型调用失败",
    "llm_timeout": "模型调用超时",
    "llm_empty_response": "模型未返回内容",
    "missing_deliverable": "交付物缺失",
    "data_reference_missing": "抓到数据但交付物零引用",
    "completion_contract_unmet": "任务契约未满足",
    "verification_failed": "验证器最后一次运行是红的，且失败后没再改文件",
    "verification_selftest_failed": "自测没跑 / 跑红 / 改动后没重跑",
    "plan_not_written": "规划模式未写入计划",
    "agent_declared_blocked": "agent 声明被阻塞",
    "subagent_verification_missing": "子代理结果无验证记录",
}


def _goal_continue_reasons(ctx, exit_reason: str) -> tuple:
    """goal_continue 弹窗的「哪条没通过」判词（2026-12-18 P0-A）。

    返回 (reason_line, pending_items)：
      reason_line  — 账本对账 reasons 优先（「端口 9200 声称已开但无跑绿探活回执」），
                     否则 exit_reason 人话归因，再否则空串（弹窗保持原样，不破老断言）；
      pending_items — active_todos 中未 done 项的 content（各截 24 字，最多 6 条，
                     口径与 turn_summary._render_segment 一致）。
    全部 best-effort：读不到任何判词 → ("", [])，弹窗退回旧文案。
    """
    reason = ""
    _mr = getattr(ctx, "_claim_mismatch_reasons", None) or []
    if _mr:
        reason = "；".join(str(r) for r in _mr)[:200]
    if not reason:
        reason = str(_GOAL_CONTINUE_EXIT_LINES.get(str(exit_reason or ""), "") or "")
    pending: list = []
    for _t in (getattr(ctx, "active_todos", None) or []):
        if not isinstance(_t, dict):
            continue
        _st = str(_t.get("status", "pending") or "pending").strip().lower()
        if _st in ("completed", "done"):
            continue
        _c = str(_t.get("content") or "").strip().replace("\n", " ")
        if _c:
            pending.append(_c[:24] + ("…" if len(_c) > 24 else ""))
        if len(pending) >= 6:
            break
    return reason, pending


def _goal_continue_last_line(ctx) -> str:
    """goal_continue 弹窗/续跑指令的「上轮收尾时 agent 最后一句」（2026-12-18 P0-B）。

    取 ctx.final_answer 最后一条非空行（剥 markdown 装饰 + 单行化 + 40 字截断），
    治旧弹窗只见任务名、看不到 agent 停在哪个断点（菜单/提问/半程）的现场
    （会话 48c6f585：agent 停在「回复数字就行 1/2/3」菜单，弹窗只回显任务原话）。
    空 final_answer → ""（老文案不破）。
    """
    _fa = str(getattr(ctx, "final_answer", "") or "")
    _lines = [l.strip() for l in _fa.splitlines() if l.strip()]
    if not _lines:
        return ""
    _last = re.sub(r"^[#\->*\s]+", "", _lines[-1]).strip()
    _last = _last.replace("\n", " ")
    if len(_last) > 40:
        _last = _last[:40] + "…"
    return _last


def _mount_goal_continue_confirm(ctx, _exit: str):
    """2026-11-20 Part A: 任务收尾「未完成任务 → 是否继续执行 <task>?」确认弹窗挂载。

    任何「存了未完成任务」的收尾（轮次耗尽/中断/数据门拒收/验证失败…）之前是**静默**
    存盘，之后可能被下一问静默接上（goal_store resume / 契约门「继续」）。用户要：
    任务结束时**立即弹**确认；拒绝 → 休眠留盘（后续 继续 / -c 仍可接），不静默续跑。

    core 零 UI：只挂 `ctx.clarification_options` + `ctx.clarification_question`，CLI 消费。

    判据（全部满足才挂）：
      - 主代理（`not ctx._is_subagent`，子代理由 orchestrator 判生死）；
      - 验证/契约门**没**挂过自己的「继续修/收手」弹窗（`not ctx._verification_blocked`，
        那个语义是「修当前任务」，不许叠第二个弹窗）；
      - **未完成**（`_goal_completed` 复用：非完成类 exit 且产出/分析护栏未放行）；
      - 有 `task_description`（拿得到可展示的任务短标签）；
      - 连续确认次数未封顶（`goal_continue_retries() < goal_continue_cap()`，防死循环）。

    返回 `(goal_continue, task_label, retries)`：retries 是**本 run 读到的**已确认次数，
    由 run_react 出口透传给 CLI，CLI 选「继续」时据此 +1 塞回 ContextVar。
    """
    _flag = False
    _label = ""
    try:
        from core.multi_agent_v2.agents.goal_store import (
            _strip_resume_suffix,
            goal_continue_cap,
            goal_continue_retries,
        )

        _retries = goal_continue_retries()
        _cap = goal_continue_cap()
    except Exception:
        _retries = 0
        _cap = 99  # 读不到 cap → 不限, 保持老行为
    if (
        not getattr(ctx, "_is_subagent", False)
        and not getattr(ctx, "_verification_blocked", False)
        and not _goal_completed(_exit, ctx.final_answer, ctx)
        and bool(str(getattr(ctx, "task_description", "") or "").strip())
        and _retries < _cap
    ):
        try:
            _raw_task = str(getattr(ctx, "task_description", "") or "")
            # 2026-11-22: 用统一 helper 取「用户原任务短标签」— 验证续跑的修复指令
            # (验证未通过/上次失败原因/只补缺的...) 是脚手架，不许进 label；回退到折叠
            # 块里的 `## 任务: ...` 原任务。helper 内部已做单行化 + 40 字截断。
            _label = _continuation_task_label(_raw_task)
        except Exception:
            _label = ""
        if _label:
            _flag = True
            if not getattr(ctx, "clarification_options", None):
                # 2026-12-18 P0-A: 判词通道 — 把「哪条没通过」（账本对账 reasons /
                # exit_reason 归因）+ pending todo 清单挂进弹窗，治旧弹窗只有任务名
                # 的"敷衍"。全空时退回旧文案（老断言不破：question 前段不变）。
                _reason_line, _pending = _goal_continue_reasons(ctx, _exit)
                _last_line = _goal_continue_last_line(ctx)
                _q = f"任务「{_label}」未完成，是否继续执行？"
                _desc_parts: list = []
                if _reason_line:
                    _desc_parts.append(f"未完成原因：{_reason_line}")
                if _pending:
                    _desc_parts.append(
                        f"剩余未做 {len(_pending)} 项：" + "；".join(_pending)
                    )
                if _last_line:
                    _desc_parts.append(f"停在：「{_last_line}」")
                _opt_desc = "\n".join(_desc_parts)
                if _desc_parts:
                    _q += "\n" + "\n".join(_desc_parts)
                ctx.clarification_options = [
                    {
                        "label": f"继续执行「{_label}」",
                        "description": _opt_desc,
                        "action": "accepted",
                    },
                    {
                        "label": "先不继续（收手）",
                        "description": "保留改动，任务标记为未完成（后续 继续 / -c 仍可接）",
                        "action": "rejected",
                    },
                ]
                ctx.clarification_question = _q
                # 出口 meta 判词槽（CLI 续跑指令消费，治"盲续"）；无判词时为空串
                try:
                    ctx._goal_continue_reason = _reason_line
                    ctx._goal_continue_pending = list(_pending)
                    ctx._goal_continue_last_line = _last_line
                except Exception:
                    pass
                logger.info(f"任务收尾未完成, 挂「是否继续执行」确认弹窗: {_label}"
                            + (f" (判词: {_reason_line[:80]})" if _reason_line else ""))
    return _flag, _label, _retries


# 2026-10-26: "分析/梳理/总结/理解/研读/读" 类任务 —— 做到一半停在文本提纲是
# 合理的"未完成"（不是 bug）。这类任务不写文件, 零交付 ≠ 完成, 必须落断点供续接。
_ANALYTIC_TASK_RE = re.compile(
    r"(分析|梳理|总结|理解|研读|解读|评估|审查|inspect|analyz|analyse|research"
    r"|summarize|understand|review)",
    re.I,
)


def _task_is_analytic(ctx) -> bool:
    """任务文本是否含"分析类"动词（用于 _goal_completed 的落断点判定）。"""
    t = _classification_task(ctx)
    return bool(_ANALYTIC_TASK_RE.search(t))


def _collect_spill_refs(ctx) -> list:
    """收集本会话已存档工具结果的 spill 路径（续接时让 LLM 直接读这些）。

    `read_file` / `execute_shell` 等大输出会被 `tool_result.spill_full_text`
    存到 `~/.xiaolei/truncated/<tool>_<sha1>.txt`。这里从 tool_results 里把
    结果文本里的存档路径抽出来，供 goal_store 快照记录 + 续接块引用。
    """
    refs = []
    import re as _re

    for r in getattr(ctx, "tool_results", None) or []:
        if not isinstance(r, dict):
            continue
        blob = ""
        _res = r.get("result")
        if isinstance(_res, str):
            blob = _res
        elif isinstance(_res, dict):
            blob = json.dumps(_res, ensure_ascii=False, default=str)
        for m in _re.finditer(r"~?/[\w./~-]+/truncated/[\w.]+\.txt", blob or ""):
            _p = m.group(0)
            if _p not in refs:
                refs.append(_p)
    return refs[:32]


# ── 环境即记忆 (2026-10-27 · 第一步): 收尾必达 + 运行痕迹 ────────────────────
# 背景: run_react 原来的三件收尾（写会话 JSON / 改会话状态 / 贴未完成便利贴）
# 全部在循环之后、且外层没有 finally。Ctrl-C 走 asyncio 取消 → CancelledError
# (BaseException) 直接穿出函数 → 三件一件都到不了 → `-c list` 看不到中断的任务。
# 这里用"薄壳 + finally 兜底"补齐，并顺手把"干到哪了"落到 runs/<sid>/。

_ACTIVE_RUN_CTX = contextvars.ContextVar("xiaolei_active_run_ctx", default=None)


def _reason_from_exc(exc: BaseException) -> str:
    """异常 → 未完成原因（与 task_continuation 的未完成集合对齐）。"""
    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
        return "user_aborted"
    return "crashed"


def _persist_goal_snapshot(ctx, task_description: str = "") -> None:
    """未完成便利贴（兼容期，2026-10-27 起降级为兼容源，清单主源是 SQLite）。

    完成类收尾 → 清除旧记录；未完成类收尾 → 保存断点。行为与本步之前一致。
    """
    try:
        from core.multi_agent_v2.agents.goal_store import (
            clear_unfinished_goal,
            save_unfinished_goal,
        )

        _exit = getattr(ctx, "exit_reason", "")
        _tp = getattr(ctx, "task_progress", None)
        _files = [
            c.metadata.get("path")
            for c in (_tp.completed_capabilities if _tp else [])
            if c.kind == "file_written" and c.metadata.get("path")
        ]
        if _goal_completed(_exit, ctx.final_answer, ctx):
            # M6 压测修复(2026-09-23): 旧代码缺参 → TypeError 被下方 except 静默吞,
            # 完成任务的旧 goal 文件永远删不掉 (goals/ 无界膨胀的根因之一)
            # 2026-10-26: idle_round_limit/loop_check_force_stop + 有正文也算完成,
            # 否则每次正常收尾都留下"未完成"快照, 下次 -c 接到的就是自己的壳。
            clear_unfinished_goal(ctx.task_description or task_description or "")
        elif (
            not ctx._is_subagent
            and (ctx.task_description or task_description or "").strip()
        ):
            _done = sum(1 for s in ctx.plan if s.status == "done") if ctx.plan else 0
            _total = len(ctx.plan) if ctx.plan else 0
            # 2026-10-26: 快照从"任务摘要"降级为"会话指针" — 权威状态在 session,
            # 不再重抄任务全文 (续接时全量重放会话 + 恢复 plan, 不是读 7 字段摘要)。
            _spill_refs = _collect_spill_refs(ctx)
            save_unfinished_goal(
                {
                    "task": ctx.task_description,  # 旧字段保留 (向后兼容 + 人类可读)
                    "exit_reason": _exit or "interrupted",
                    "rounds_done": ctx.react_depth,
                    "max_rounds": ctx.max_iterations,
                    "blocked_reason": getattr(ctx, "_blocked_reason", ""),
                    "blocked_streak": getattr(ctx, "_blocked_streak", 0),
                    "progress_note": getattr(ctx, "_goal_progress_note", ""),
                    "plan_summary": (
                        f"{_done}/{_total} steps done" if _total else "纯 ReAct 模式"
                    ),
                    "files_written": _files,
                    # ── 会话指针 (2026-10-26): 权威状态在 session, 不重抄任务; plan 已废 ──
                    "session_id": getattr(ctx, "_session_id", "") or "",
                    "spill_refs": _spill_refs,
                }
            )
        # M6 压测修复(2026-09-23): 目标箱 GC — 过期淘汰 + 超额淘汰, 防无界膨胀
        try:
            from core.multi_agent_v2.agents.goal_store import prune_old_goals

            prune_old_goals()
        except Exception:
            pass
    except Exception as _e:
        logger.debug(f"goal 持久化失败: {_e}")


def _register_session_row(sid: str, task: str, retries: int = 1) -> bool:
    """C10 墓碑 (2026-11-18): agent 流水不再写 SQLite `sessions` 表 — 纯 no-op，签名保留。

    C10 拍板：JSONL 账本是会话流水唯一真相源，`StandardSessionDB.upsert` 停写；
    sessions/messages 表只留给 web 桥 (ui_session_bridge) 与老会话兼容读口。
    会话登记/状态从此走 JSONL 账本 + runs/<sid>/ run_state。
    回滚 = 恢复旧函数体（`StandardSessionDB().upsert(sid, status="running",
    parent_id=None, meta={"task": ...[:500]})` + 重试 WARNING）。

    一律返回 True，让调用点 6776 的「登记 → running」打印路径保持稳定。
    """
    if not sid:
        return False
    # C10: SQLite sessions upsert 已退役（2026-11-18 拍板）——无写入。
    del task, retries  # 签名保留（调用点不变），参数不再使用
    return True


def _stable_checkpoint_sid(ctx) -> str:
    """断点检查点的稳定 sid。

    以当前工作目录为锚（同一项目共享断点池，跨 CLI 启动/会话可见），
    做文件名安全转换。避免用会话 UUID（每次启动都变，跨会话找不到断点）。
    """
    try:
        from core.paths import data_path as _dp  # noqa: F401  (只用路径拼接语义)

        cwd = getattr(ctx, "_cwd", None) or os.getcwd()
        import hashlib

        digest = hashlib.sha256(str(cwd).encode("utf-8")).hexdigest()[:16]
        return f"ckpt_{digest}"
    except Exception:
        return "ckpt_default"


def _persist_run_state(ctx, task_description: str, reason: str = "") -> None:
    """收尾落盘 —— 正常收尾 / 取消 / 异常退出共用，幂等。

    约束: **只做同步 IO**。取消路径里第一个 await 会立刻二次抛 CancelledError,
    所以这里不许出现 await（文件写 + sqlite 写都是同步的）。
    """
    if ctx is None or getattr(ctx, "_run_state_persisted", False):
        return
    ctx._run_state_persisted = True
    if reason and not str(getattr(ctx, "exit_reason", "") or "").strip():
        ctx.exit_reason = reason

    # 数据 grounding 门拒收后 exit_reason 如实标 data_reference_missing — 供 -c 续接
    # 时诊断"为什么没完成"。`_data_ref_blocked=True` 表示"本次 run 数据门最后拒收了",
    # 此时 ctx.exit_reason 必为 generic 原因 (round_limit / middleware_kill_* /
    # completed_with_answer 的文本残流), 直接覆盖; 若 gate 放行 (=False) 不动。
    # 2026-10-27: 从 goal 快照挪到这里 —— run_state 的 meta 也必须是同一个原因值。
    if getattr(ctx, "_data_ref_blocked", False):
        ctx.exit_reason = "data_reference_missing"

    _exit = str(getattr(ctx, "exit_reason", "") or reason or "interrupted")
    try:
        _done = _goal_completed(_exit, str(getattr(ctx, "final_answer", "") or ""), ctx)
    except Exception:
        _done = False

    # ① 会话 JSON（老回放源，兼容）
    _save = getattr(ctx, "_save_history_fn", None)
    if _save is not None:
        try:
            _save()
        except Exception:
            pass

    # ①.5 turn_summary 落盘 (2026-11-08, 对齐 OpenCode Summarize 时机):
    # 轮末把「做了什么/正在做/改了哪些文件/接下来」写成结构化摘要, 供下一轮
    # 用 build_summary_fold_block 做 msgs[summaryInex:] 折叠。失败静默, 不阻断。
    try:
        from .turn_summary import save_turn_summary

        _tsum_sid = str(getattr(ctx, "_session_id", "") or "")
        if _tsum_sid and not getattr(ctx, "_is_subagent", False):
            # 2026-11-30 P0-2: 便签补"已改文件"地图 — 与 goal 快照/run_state
            # 同源 (run_state._files_written: TaskProgress file_written 能力项),
            # 下一 run 开场从便签直接拿断点, 不回翻日志。
            _tsum_files: list = []
            try:
                from core.memory import run_state as _rs_tsum
                _tsum_files = _rs_tsum._files_written(ctx) or []
            except Exception:
                _tsum_files = []
            # 2026-12-17 checkpoint-truth: 传客观账本给便签做事实投影。
            _tsum_facts = None
            try:
                from core.memory import fact_ledger as _fl_tsum
                _tsum_facts = _fl_tsum.current(ctx)
            except Exception:
                pass
            save_turn_summary(
                _tsum_sid,
                str(task_description or ""),
                str(getattr(ctx, "final_answer", "") or ""),
                exit_reason=str(getattr(ctx, "exit_reason", "") or _exit),
                completed=bool(_done),
                todos=getattr(ctx, "active_todos", None),
                files_written=_tsum_files,
                facts=_tsum_facts,
            )
    except Exception:
        pass

    # ② 运行痕迹 + 会话状态（主源）
    try:
        from core.memory import run_state as _rs

        _rs.finalize(ctx, _exit, completed=_done)
        if _done:
            _rs.mark_done(str(getattr(ctx, "_session_id", "") or ""), _exit)
    except Exception:
        logger.debug("run_state 收尾失败", exc_info=True)

    # ④ Checkpoints（2026-11-26，对标 OMB shadow git）：影子快照落盘。
    #    非完成类 exit_reason（任务失败/中断/轮次耗尽/质检未通过…）时**无条件**
    #    best-effort 落一版，供断点续跑自动找回；完成类只在 XIAOLEI_CHECKPOINTS=1
    #    时落盘，避免无谓磁盘占用。显式 /checkpoint save 不受此开关限制。
    #    sid 取稳定值（解析后的 cwd），使跨 CLI 启动/会话的断点可见。
    #    整段 best-effort，git 不可用绝不影响主链路收尾。
    try:
        _is_done = _goal_completed(_exit, str(getattr(ctx, "final_answer", "") or ""), ctx)
        _should_snapshot = (not _is_done) or os.environ.get(
            "XIAOLEI_CHECKPOINTS", ""
        ).strip().lower() in {"1", "on", "true", "yes"}
        if _should_snapshot:
            from core.services.checkpoints import snapshot as _ckpt_snapshot

            _stable_sid = _stable_checkpoint_sid(ctx)
            _ckpt_snapshot(
                _stable_sid,
                workdir=str(getattr(ctx, "_cwd", None) or os.getcwd()),
                label=f"turn exit={_exit}",
            )
    except Exception:
        pass

    # ④.5 统一断点装订（2026-12-18 P0-C）: A git sha + D 任务段 + E 事实账本
    #    + 对话账本 offset → runs/<sid>/checkpoints/cp_N.json。读侧本轮不迁移，
    #    先让"断点真相"装订起来；模块内部全 best-effort，主代理才写。
    try:
        from core.memory import checkpoint_unified as _cu
        _cu.record_checkpoint(ctx, _exit)
    except Exception:
        pass

    # ③ 未完成便利贴（兼容期双写；读侧主源已切到 SQLite）
    _persist_goal_snapshot(ctx, task_description)


def _mechanical_answer_from_tool_results(
    ctx: Any,
    task_text: str = "",
    max_lines: int = 40,
) -> str:
    """收尾机械交代 — LLM 总结不可用时，用工具流水拼一份**诚实的**答复。

    2026-10-27 真机根因 (cli.py 会话 df20ffb3): 模型只调 update_goal 不写正文,
    收尾 LLM 总结超时/空回复 → 落到"取最后一条成功工具结果"兜底 → 那条恰好是
    `update_goal` 的系统回执 ("✅ 完成声明已记录..."), 被当成答案打印给用户,
    且从未落库 (零 assistant 行)。用户看到的就是"执行完了, 没给我回复"。

    本函数只陈述事实: 跑了哪些工具、成功/失败、读了哪些文件、写了哪些文件、
    失败原因。零 LLM 成本, 永不抛。控制面工具 (update_goal/write_todos) 的
    回执**不进正文**, 只作为"已声明完成"的事实出现。

    返回空串 = 没有任何实质工具流水 (调用方退回原行为, 不脑补)。
    """
    try:
        from core.multi_agent_v2.tools.tool_result import from_handler as _fmt

        rows = []
        for tr in getattr(ctx, "tool_results", None) or []:
            tc = tr.get("tool_call") or {}
            name = str(tc.get("name") or "?")
            if name in _CONTROL_PLANE_TOOLS:
                continue
            rows.append((name, bool(tr.get("success")), tr.get("result", ""), tr))
        if not rows:
            return ""
        ok_n = sum(1 for r in rows if r[1])
        fail_n = len(rows) - ok_n
        _reads, _writes, _fails = [], [], []
        for name, ok, raw, tr in rows:
            args = (
                (tr.get("tool_call") or {}).get("arguments")
                or tr.get("arguments")
                or {}
            )
            if isinstance(args, str):
                try:
                    import json as _json

                    args = _json.loads(args)
                except Exception:
                    args = {}
            _path = str(
                (args or {}).get("path") or (args or {}).get("file_path") or ""
            ).strip()
            if ok:
                if name in ("read_file", "read_files") and _path:
                    _reads.append(_path)
                elif name in ("write_file", "edit_file") and _path:
                    _writes.append(_path)
            else:
                txt = str(_fmt(raw) or "").strip().replace("\n", " ")[:120]
                _fails.append(f"{name}: {txt or '失败'}")

        lines = [
            "## 本次执行交代（模型未给出正文，以下由 harness 按工具流水机械汇总）",
            f"任务: {str(task_text or getattr(ctx, 'task_description', '') or '')[:200]}",
            f"工具调用 {len(rows)} 次（成功 {ok_n} / 失败 {fail_n}）",
        ]
        if _writes:
            lines.append("已写入文件: " + ", ".join(dict.fromkeys(_writes))[:600])
        if _reads:
            lines.append("已读取文件: " + ", ".join(dict.fromkeys(_reads))[:600])
        if _fails:
            lines.append("失败步骤:")
            lines.extend(f"  - {x}" for x in _fails[:8])
        # 关键输出片段 — 取最后一次成功的非控制面工具结果 (可能含实质数据)
        _last_txt = ""
        for name, ok, raw, tr in reversed(rows):
            if ok:
                _t = str(_fmt(raw) or "").strip()
                if _t and _t not in ("None", "(无输出)"):
                    _last_txt = _t
                    break
        if _last_txt:
            lines.append("最后一次成功步骤的输出片段:")
            lines.append(_last_txt[:800])
        if any(
            str((tr.get("tool_call") or {}).get("name")) in _CONTROL_PLANE_TOOLS
            for tr in (getattr(ctx, "tool_results", None) or [])
        ):
            lines.append("（模型曾声明任务完成，但没有输出正文；以上为实际执行痕迹。）")
        # P1 Problem 1: 按 exit_reason 给机械兜底追加下一步建议
        _me_exit = getattr(ctx, "exit_reason", "") or ""
        if _me_exit:
            _me_hint = {
                "middleware_kill": "中间件强制终止：建议换工具或调整参数后重发；步数将尽时先交付部分结果再 xiaolei -c 续接。",
                "idle_round_limit": "轮次耗尽：建议优先写交付物，先交付部分结果，再用 xiaolei -c 续接。",
                "llm_timeout": "LLM 调用超时：建议减少单轮上下文、拆段执行，或增大工具 timeout。",
                "subagent_idle_timeout": "子代理空闲超时：建议检查子代理是否卡在同一工具，重发时加大工具 timeout。",
                "data_reference_missing": "数据 grounding 缺失：建议先 re-read 关键文件或 re-fetch 数据后再产出。",
                "verification_failed": "验证器未通过：建议根据验证器输出定位失败文件，针对性修复后重跑。",
                "verification_claim_unbacked": "声称验证但无证据：建议真运行验证器并贴输出，不得无证据声称 All checks pass。",
                "verification_selftest_failed": "自测脚本失败：建议查看 Traceback/AssertionError，针对性修复后重跑 python3 xxx.py。",
            }.get(_me_exit, "终止原因未明：建议给出≥2 条可执行下一步（换什么工具/什么参数/什么路径）。")
            lines.append(f"下一步建议（按终止原因 {_me_exit}）：{_me_hint}")
        lines.append(
            "注：以上是机械记录，不是模型的分析结论。如需结论，请重试或明确说「请用一段话回答」。"
        )
        return "\n".join(lines[: max_lines + 6])
    except Exception:
        return ""


def _apply_orch_ledger_attribution(ctx: Any, agent: Any) -> None:
    """T1 账本归因透传（2026-11-05, B4 依赖接通的遗留项）。

    SharedBus 操作账本 (T1) 的写侧门控是「ctx 带 agent_id + node_label」——
    非编排会话必须为空，宁可零入账也不污染账本。而 RunContext 是在这里新建的，
    所以只有**编排节点**（orchestrator._execute_agent 在其 pool_agent 上打的
    `_ledger_node_label` 标记）才把归因写进来；主代理 / 子代理 spawn / 直接调用
    的 agent 没这个标记 → 三字段保持空串 (负向)。

    缺字段 / 任何异常都静默跳过：归因失败绝不能影响执行。
    """
    try:
        node_label = str(getattr(agent, "_ledger_node_label", "") or "")
        if not node_label:
            return
        ctx.agent_id = str(getattr(agent, "agent_id", "") or "")
        ctx.node_label = node_label
        ctx.role = str(getattr(agent, "_ledger_role", "") or "")
    except Exception:
        return


# ── 2026-11-07 C: 工具可用性预检 (run_react 入口, 主代理 only) ─────────────
# 根因: FallbackHandler.handle_all_unavailable 是 V1 遗留, 全仓无生产调用方
# (2026-10-07 调研 §2.4 死路径)。V2 架构里"工具全挂"场景 LLM 闷头跑 10 轮
# 全失败才收尾, 用户体验 = 无"给几个方案挑"的弹窗。
# 本预检在 run_react 入口 (chain.on_start 之后, 主循环之前) 检查可用工具:
#   - 工具注册表为空 / get_tools_for_task 返回 0 个 → 调 FallbackHandler
#     .handle_all_unavailable → 其 ASK_USER 策略触发 CLI 注入的
#     _fallback_ask_cb (select_option radiolist) → 用户挑方案 → 早退。
# 红线:
#   - core 零 UI (FallbackHandler 是 core 层, 弹窗经 CLI 注入的回调, 合规);
#   - 子代理跳过 (is_subagent=True 时工具面收窄是 by design, 全挂不该问用户);
#   - 工具注册表非空时预检不触发 (get_tools_for_task 按任务筛, 0 个 = 任务
#     面收窄而非"全挂", 不弹); 真"全挂" = 注册表本身空 (插件全坏/MCP 全断)。
#   - 任何异常 → 不拦 (宁漏勿误杀, 与 _collect_output_evidence 同口径)。
_TOOL_PREFLIGHT_DISABLED = os.environ.get("XIAOLEI_TOOL_PREFLIGHT") == "0"


async def _preflight_tool_availability(
    ctx: Any, task_description: str, is_subagent: bool
) -> Optional[dict]:
    """工具可用性预检 → 全挂时早退 dict (走 FallbackHandler ASK_USER 弹窗)。

    返回 None = 预检通过 (工具可用, 继续主循环) 或 预检不适用 (子代理/关闭)。
    返回 dict = 早退结果 (结构对齐 run_react 的 return, 调用方直接 return)。
    """
    if _TOOL_PREFLIGHT_DISABLED or is_subagent:
        return None
    try:
        from core.multi_agent_v2.tools.tool_registry import get_tool_registry

        reg = get_tool_registry()
        # 注册表 _tools dict (内置 + 插件 + MCP stub) 为空 = 真"全挂";
        # 非空但按任务筛选为 0 = 收窄 by design, 不弹。
        _all_tools = list(getattr(reg, "_tools", {}).values())
        if len(_all_tools) > 0:
            return None
        # 注册表全空 — 真"全挂", 走 FallbackHandler
        from core.services.fallback_handler import get_fallback_handler

        fh = get_fallback_handler()
        result = await fh.handle_all_unavailable(
            user_message=str(task_description or ""),
            unavailable_tools=["(工具注册表为空, 全部不可用)"],
            error_context="工具注册表在启动时为空 (插件全坏/MCP 全断/加载失败)",
            ask_user_callback=getattr(fh, "ask_user_callback", None),
        )
        # FallbackResult: ASK_USER 策略已触发 _fallback_ask_cb (select_option);
        # user_answer 非 None = 用户挑了方案, 早退让用户下轮带着方案重跑
        if result.user_answer:
            return {
                "success": False,
                "answer": (
                    f"当前所有工具不可用, 已提供 {len(result.questions[0]['options']) if result.questions else 4} "
                    f"个备选方案, 您选择了「{result.user_answer}」。"
                    f"请基于此方案重新发起任务。"
                ),
                "answer_display": "",
                "answer_card": None,
                "iterations": 0,
                "tool_results": [],
                "exit_reason": "all_tools_unavailable_user_chose",
                "llm_suspended_cause": "",
                "first_call_budget": 0.0,
                "phase": "exploring",
                "diagnostic": result.message or "",
                "error": result.message or "",
                "clarification_options": None,
                "clarification_question": None,
            }
        # 用户取消 / 非 TTY (user_answer=None) → 不拦, 继续主循环 (LLM 文字回复兜底)
        return None
    except Exception as _e:
        logger.debug(f"工具预检跳过 (不拦主循环): {_e}")
        return None


def _restore_todos_on_run_start(ctx: Any) -> None:
    """P1.2 2026-12-05: run 开工恢复会话 todo 清单（交接报告 §2.4/§3）。

    已知坑：续轮 ctx.active_todos 是空的（:4382 不恢复），底栏读的是按 sid
    注册表 —— 进程重启后进程内注册表丢失 → 「陈旧 3/5」现场。现在：
    ctx.active_todos 为空时读回 <state_dir>/todos/<sid>.json 落盘文件，
    回填 ctx + 注册表，TUI 底栏/面板/回执读到的是最新真值。
    Best-effort：任何异常吞掉，恢复路径绝不阻断开工。
    """
    try:
        sid = str(getattr(ctx, "session_id", "") or "")
        if not sid or getattr(ctx, "active_todos", None):
            return
        from core.multi_agent_v2.tools import todo_store
        from core.multi_agent_v2.tools.tool_registry import _ACTIVE_TODOS_BY_SID

        # P2-B: 跨轮续接恢复计划版本锚（取存档最大 gen，不倒退）。
        # 与是否有 persisted todos 无关：archive 可能存在而 todos 未落盘，
        # 因此放在 todos 加载之前独立执行。
        try:
            from core.multi_agent_v2.tools import plan_revision_store as _prs  # noqa: WPS433
            _latest_gen = _prs.latest_generation(sid)
            _cur_gen = int(getattr(ctx, "plan_generation", 0) or 0)
            if _latest_gen > _cur_gen:
                ctx.plan_generation = _latest_gen
        except Exception:
            pass

        todos = todo_store.load_persisted_todos(sid)
        if not todos:
            return
        ctx.active_todos = [dict(t) for t in todos]
        _ACTIVE_TODOS_BY_SID[sid] = [dict(t) for t in todos]
    except Exception:
        pass


def _finalize_todos_on_exit(ctx: Any) -> None:
    """P1.3 2026-12-05: 强制终止（middleware_kill_*）前把 todo 清单校准 + 落盘。

    08:34 现场（§2.6 卡住时清单不更新）：stuck 在 spec_reconcile 反复红、
    清单冻结在 2/6 而实际 12 节完成。被杀前用 plan 步骤真实进度校准
    （sync_todos_from_plan，只写高置信度匹配）再持久化，下次续接/底栏
    读到真进度而非冻结值。Best-effort：永不抛。
    """
    try:
        from core.multi_agent_v2.tools import todo_store
        from core.multi_agent_v2.tools.tool_registry import (
            _ACTIVE_TODOS_BY_SID,
            sync_todos_from_plan,
        )

        sync_todos_from_plan(ctx)
        sid = str(getattr(ctx, "session_id", "") or "")
        if not sid:
            return
        todos = getattr(ctx, "active_todos", None) or _ACTIVE_TODOS_BY_SID.get(sid) or []
        if todos:
            todo_store.persist_todos(sid, todos)
    except Exception:
        pass


async def run_react(
    task_description: str,
    max_rounds: int = 0,
    model: str = "",
    personality_prompt: str = "",
    agent: Any = None,
    allowed_tools: Optional[List[str]] = None,
    disallowed_tools: Optional[List[str]] = None,
    tool_preference: Optional[set] = None,
    is_subagent: bool = False,
    use_plan: bool = False,
    user_id: str = "",  # 修复 #003: 接收并设置到 ctx.user_id
    session_id: str = "",  # 修复(B): 跨回合记忆——同一会话复用同一 session，历史不丢
    session_bot: str = "",  # B1 2026-10-30: 归属 bot（JS 快照按工作区分目录）
    goal_anchor: str = "",  # P0-2B: 独立任务锚点 — 每轮 system 复注，压缩后目标不丢
    max_wall_seconds: Optional[float] = None,  # 本回合的墙钟预算（子代理 = 内层超时）
    readonly_shell: bool = False,  # 2026-11-05: 受控只读 shell (analyze/explore 子代理)
    activity_ref: Optional[
        list
    ] = None,  # 2026-11-15 (P1): 外部活动戳 [monotonic]，spawn 侧 stall 看门狗轮询
    busy_ref: Optional[
        list
    ] = None,  # 2026-11-15 (P1): 工具在飞标记 [monotonic|0]，配合更宽的在飞窗口
    thinking_mode: bool = False,  # 2026-11-15 (P1): 思考模式 — 控制是否向 system prompt 注入 thinking 模块
    plan_only_mode: bool = False,  # 2026-11-20 (plan-only): 规划模式 — 只写计划, 执行类工具隐藏+拒绝
    trivial_exempt: bool = False,  # 2026-11-29: 外层循环(/goal /loop)驱动时传 True ——
    # 批处理任务的短文案不是「闲聊」，不许落进 P0 trivial 短路没收工具（现场 0d47ab51）
    bot_policy_gate: Optional[Dict[str, Any]] = None,  # 2026-12-12 (item ①): 派活 bot 规矩门
    # {"strict": True, "bot": 名, "allow": 放行集(core 归一后)} — strict B (permission=ask)
    # 派子代理时由 spawn.task 构建; 非 bot/非 strict 传 None, 执行层零回归
) -> dict:
    """快捷入口：直接用 ReActCore 处理任务"""
    print(f"\n{'='*70}")
    print(f"[DEBUG-REACT] run_react 开始 | 任务: {str(task_description)[:120]}")
    print(f"[DEBUG-REACT] max_rounds={max_rounds} | model={model} | session_id={session_id}")
    print(f"{'='*70}\n")
    if max_rounds == 0:
        max_rounds = _MAX_ROUNDS

    ctx = RunContext(task_description)
    ctx.thinking_mode = thinking_mode
    ctx.plan_only_mode = plan_only_mode
    ctx.max_iterations = max_rounds
    # 2026-12-08 /qa skip: CLI 设的一次性「下一轮跳过质检」标记在 run 入口消费,
    # 变成 per-ctx 标记（env 立即复位, 不影响后续轮次/会话）。
    if os.environ.pop("XIAOLEI_QA_SKIP_ONCE", "") == "1":
        ctx._quality_gate_skip_this_run = True
        logger.info("/qa skip: 本轮跳过质检门（一次性标记已消费）")
    # 2026-10-27 根治 KeyError: slice(None, 500, None) —
    # 入参 task_description 在调用方类型未钉死时可能是 int/dict/None (旧现场
    # 51e023dc33f1 栈被截断无 traceback 无法定位)。统一转 str, 本函数内所有
    # task_description[:N] 切片走 _task_safe, 永不炸; ctx.task_description
    # (RunContext 构造时已存原文) 不受影响, 主循环语义不变。
    _task_safe = str(task_description or "")
    # Scheme A: @critical_path 标记 — 标记及之前的全部文本为历史噪声，剥离后
    # 仅保留标记后内容作为本轮任务；同时设为 goal_anchor，确保压缩后目标不丢。
    _cp_idx = _task_safe.find("@critical_path")
    if _cp_idx >= 0:
        _clean_task = _task_safe[_cp_idx + len("@critical_path"):].strip()
        ctx.task_description = _clean_task
        _task_safe = _clean_task
        ctx._goal_anchor = _clean_task
        logger.info(f"@critical_path 剥离历史噪声，任务锚定为: {_clean_task[:80]}")
    # 环境即记忆 (2026-10-27): 把"当前正在跑的 ctx"挂到 ContextVar —— 薄壳
    # run_react 在 CancelledError/KeyboardInterrupt 兜底时靠它找到 ctx 落盘。
    # token 存在 ctx 上, 由薄壳 finally 复位（support 嵌套: 子代理在同 task 里起）。
    try:
        ctx._run_ctx_token = _ACTIVE_RUN_CTX.set(ctx)
    except Exception:
        ctx._run_ctx_token = None
    # 2026-10-21: 墙钟预算 —— 分析型子代理常常"读得很欢但收不了尾", 600s 到点被
    # hard-timeout 掐死时 write_file 还是 0 次 (e2e4/e2e5/e2e6 全这样)。
    # 拿到预算后, 用到 75% 就强推一次"先写交付物"。
    ctx._react_started_at = time.time()
    # 2026-11-15 (P1): spawn 侧 stall 看门狗的数据源 —— 外部传进来的单元素 list，
    # `_touch_agent_activity` 每次产出（LLM 成功回复 / 工具批成功 / 工具批起跑）刷新。
    # 起跑先置一次，否则"起跑到第一次产出"这段会被当成 idle。
    if activity_ref is not None:
        try:
            activity_ref[0] = time.monotonic()
            ctx._activity_ref = activity_ref
        except Exception:
            ctx._activity_ref = None
    # 2026-11-15 (P1): 工具在飞标记 —— spawn 侧用「更宽的在飞窗口」（默认 1200s）
    # 判活, 否则一个跑满 600s 预算的 execute_shell 会被 450s 空闲窗口误杀。
    if busy_ref is not None:
        try:
            busy_ref[0] = 0.0
            ctx._busy_ref = busy_ref
        except Exception:
            ctx._busy_ref = None
    if max_wall_seconds:
        try:
            ctx._wall_budget_s = float(max_wall_seconds)
        except (TypeError, ValueError):
            ctx._wall_budget_s = None
    ctx.session_id = session_id  # P2-2: 透传给工具层, 写去重按会话分桶
    ctx._cwd = os.getcwd()  # 断点检查点稳定 sid 的锚（跨会话可见）
    # T1 账本归因 (编排节点才写; 见 _apply_orch_ledger_attribution)
    _apply_orch_ledger_attribution(ctx, agent)
    # P1.2 2026-12-05: 恢复持久化 todo 清单 (续轮/重启后 ctx.active_todos 为空),
    # 底栏/面板不再读到进程重启后丢失的冻结陈旧值。best-effort 内部吞异常。
    _restore_todos_on_run_start(ctx)
    # 2026-12-03 Phase0: 开工前冻结任务规格（spec 一等公民）。
    # 必须用**用户原始任务文本**（goal_anchor 或 task_description），不能用
    # agent 自写的 active_todos —— agent 砍功能时会同步改 todo，冻结就失效。
    # 2026-12-19 (0fa9f012 根因③): goal_anchor 可能是外层循环拼的脚手架体
    # (【本阶段任务】+【用户最新回复】+阶段回填块, loop_manager 现场) —— 回填块
    # 里上一阶段产出的实体(如 task_queue.py) 会被规格对账门当成「任务书点名」
    # 硬缺项。统一过 strip_agent_scaffold 剥掉脚手架/回填块, 锚点里的真实任务
    # 需求保留; 空锚点退回 task_description (本身已剥脚手架, 幂等)。
    _spec_source = (
        strip_agent_scaffold(goal_anchor)
        if goal_anchor
        else ""
    ) or strip_agent_scaffold(task_description) or ""
    # 跨轮 spec diff: 上一轮的 spec 快照保留下来，本轮构建新快照后比较,
    # 检测 spec token 是否被砍掉/篡改。首次 run 时 prev 为 None，不误杀。
    _spec_prev = getattr(ctx, "spec_snapshot", None)
    if _spec_prev is not None:
        ctx._spec_snapshot_prev = _spec_prev
    ctx.spec_snapshot = {"raw": _spec_source, "version": 1}
    # 2026-12-07 P2: LLM 语义验收准则抽取（XIAOLEI_SPEC_CRITERIA_LLM）
    # 任务书原文 → kind 化验收准则，挂进 spec_snapshot["criteria"]，供 update_goal
    # 门/QC 面消费。全程 try/except，失败只 debug 日志，绝不阻断开工。
    from core.multi_agent_v2.agents.spec_evidence import llm_extract_criteria, spec_criteria_mode
    _crit_mode = spec_criteria_mode()
    if _crit_mode == "auto":
        try:
            _ctx_brief = "" if goal_anchor else strip_agent_scaffold(str(task_description or ""))[:4096]
            _c = await llm_extract_criteria(_spec_source, _ctx_brief)
            ctx.spec_snapshot["criteria"] = _c
            ctx.spec_snapshot["criteria_source"] = "llm" if _c else "fallback"
        except Exception as _ce:  # noqa: BLE001
            logger.debug(f"spec criteria LLM 抽取跳过: {_ce}")
            ctx.spec_snapshot["criteria"] = None
            ctx.spec_snapshot["criteria_source"] = "fallback"
    else:
        ctx.spec_snapshot["criteria"] = None
        ctx.spec_snapshot["criteria_source"] = "off"
    # 2026-12-04 P0: 规格跨轮 diff — 检测 spec token 被砍/篡改，注入提醒
    _spec_diff = spec_diff(getattr(ctx, "_spec_snapshot_prev", None), ctx.spec_snapshot)
    if _spec_diff["removed"] or _spec_diff["changed"]:
        _reminder = (
            "【spec 跨轮变更提醒】本轮规格快照与上轮相比出现缺项/变更："
            f"removed={_spec_diff.get('removed', [])}, changed={_spec_diff.get('changed', [])}。"
            "不要擅自裁剪需求：规格 token 一经冻结，任何砍除/改动都必须走决策点弹窗征求用户同意。"
        )
        _fi = list(getattr(ctx, "forced_instructions", None) or [])
        if _reminder not in _fi:
            _fi.append(_reminder)
            ctx.forced_instructions = _fi
    if goal_anchor:
        # P0-2B: 独立 goal_anchor（= task_description 原文），每轮 system 块复注。
        # 对齐现有 knowledge_context 首位注入的做法，但锚定任务而非 RAG，
        # 确保子代理上下文压缩后任务目标不会随摘要丢失。
        ctx._goal_anchor = goal_anchor
    if model:
        ctx.model_override = model
    if personality_prompt:
        ctx.personality_prompt = personality_prompt
    if user_id:
        ctx.user_id = user_id  # 修复 #003: 透传给 RunContext
    if session_id:
        ctx._session_id = session_id  # 修复(B): 跨回合记忆——复用传入的会话 id
    ctx._readonly_shell = bool(
        readonly_shell
    )  # 2026-11-05: 受控只读 shell 标记 (tool_executor 注入 execute_shell args)
    if session_bot:
        ctx._session_bot = (
            session_bot  # B1 2026-10-30: 归属 bot（execute_python 子进程 env 注入）
        )

    # TUI: 新会话边界事件 — 防止旧 run 的 agent_task 残留显示 (2026-10-18 移交卡 #2)
    try:
        from core.multi_agent_v2.agents.subagent.events import EventKind
        from core.multi_agent_v2.agents.subagent.events import emit as _emit_session

        _emit_session(EventKind.SESSION_START, "main", "", "", ts=time.time())
    except Exception:
        pass

    # ── 未完成目标恢复（goal_store 持久化）──
    # 上次 blocked/round_limit 收尾的目标，本次续跑时注入已有进度，agent 不从零开始。
    # "继续"类恢复指令 → 直接改写 task_description 为原任务（generate_plan 只看任务本体，
    # 不看 forced_instructions — 只注入提示会生成"检查上下文"的错误计划，真实测试已验证）
    try:
        from core.multi_agent_v2.agents.goal_store import (
            _strip_resume_suffix,
            load_unfinished_goal,
        )

        # 2026-10-27: goal_store.load_unfinished_goal 内部对 task_description 调 .strip()
        # (期望 str) — 非 str 入参 (int/dict) 会 AttributeError。用 _task_safe 传 str,
        # 主路径语义不变 (str 入参 str(...) 是无操作)。
        _prev_goal = load_unfinished_goal(_task_safe)
        # CLI -c 注入的续接块已是权威续接载体: 任务里内嵌 <任务接续> 块(含原任务全文)
        # 会命中文档匹配 (saved in td), 误触发 goal-resume 重写会把块从 LLM 输入里抹掉
        # (e2e L508 守卫: "任务接续" 必须进新会话 LLM 输入)。块在场时跳过重写, 保留块。
        if (
            _prev_goal
            and not is_subagent
            and "<任务接续>" not in str(task_description or "")
        ):
            # 修复(goal叠加): 先剥离上次注入的"（从上次断点继续…）"后缀再拼，
            # 防止续跑链层层叠加（实测 goal 文件里后缀出现两次）
            _orig_task = _strip_resume_suffix(str(_prev_goal.get("task", "")).strip())
            if _orig_task:
                ctx.task_description = (
                    f"{_orig_task}（从上次断点继续：已完成的部分不要重做，"
                    f"先检查已有产物再补齐缺失部分）"
                )
            # 修复(记账真相): 保存用户原始输入——finalize 落 STM/账本时用，
            # 不然记忆里记的是被 goal 改写后的任务，用户原话被劫持
            if not getattr(ctx, "_raw_user_input", ""):
                ctx._raw_user_input = task_description
            ctx._goal_resumed = True
            ctx.forced_instructions = (
                get_builder()
                .load("system/goal_resume")
                .format(
                    exit_reason=_prev_goal.get("exit_reason", "?"),
                    rounds_done=_prev_goal.get("rounds_done", 0),
                    orig_task=_orig_task[:200] or "(同任务)",
                    files_written=", ".join(_prev_goal.get("files_written", []))
                    or "无",
                    progress_note=str(_prev_goal.get("progress_note", ""))[:150]
                    or "无",
                    blocked_reason=str(_prev_goal.get("blocked_reason", ""))[:150]
                    or "无",
                )
                .rstrip("\n")
            )
            logger.info(f"检测到未完成目标，已恢复任务上下文: {_orig_task[:60]}")
    except Exception as _e:
        logger.debug(f"goal 恢复检查失败: {_e}")

    # P3 (2026-10-20): 新任务回合 → 上一轮的大输出回放存档一律作废。
    # 回放的适用窗口只应是"同一任务内的反复探查"; 用户说"再看看 / 重新查一下"也是新回合,
    # 必须真跑 — 否则会拿上一轮的旧存档糊弄用户 (会话 id 在 -c/REPL 下是复用的)。
    try:
        from core.multi_agent_v2.tools.tool_registry import invalidate_shell_replays

        invalidate_shell_replays(
            str(getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or "")
        )
    except Exception:
        pass

    # ponytail: 不再对 "Phase 1 扫描" 做特殊限制，走通用 ReAct 流程
    ctx.allowed_tools = allowed_tools
    ctx.disallowed_tools = disallowed_tools
    # 2026-12-12 (item ①): 派活 bot 规矩执行层门配置 — 只读给 tool_executor
    # 的 bot_policy_exec_gate; None = 非 strict bot 派活, 执行层零回归。
    ctx.bot_policy_gate = bot_policy_gate
    if tool_preference:
        ctx.tool_preference = tool_preference
    ctx._is_subagent = is_subagent
    # 2026-11-11: 「继续修」续接计数跨 run 继承 (CLI 弹窗选「继续」→ 用
    # verify_claim.verification_followup(...) 包住续跑, 这里读出来 → 门侧不再二次弹窗)。
    try:
        from core.multi_agent_v2.agents.verify_claim import (
            verification_followup_retries,
        )

        ctx._verification_blocked_retries = verification_followup_retries()
    except Exception:  # noqa: BLE001
        ctx._verification_blocked_retries = 0

    # 2026-10-17 缺陷2: read_file/shell 去重计数已改为 handler 层会话分桶
    # (tool_executor 注入 _session_id, key=<sid>|<cmd/file>), 故不再在 run_react 入口全清 —
    # 全清会让"用户换个说法再问"跨轮失效, agent 重新循环探查 (baidu 真实日志)。
    # 桶在会话内累计, 各 handler 侧 4096 上界整桶淘汰最旧, 无进程级清理需求。
    # (原 block 还隐含 bug: _handle_execute_shell 未 import, NameError 被 except 吞掉,
    #  shell 计数从未真正被重置过; 现两路语义统一为"会话内跨轮累计")

    # 默认启用上下文预算管理
    ctx.context_budget = ContextBudgetManager()

    # P0 trivial 短路（2026-11-25）：短 prompt + 无工具意图 + 无文件引用 →
    # 跳过工具循环（旧行为 17 次工具调用烧 30s），直接单轮 LLM 回。
    # 子代理不短路（子代理任务面收窄 by design，且主代理已判过 trivial）。
    # 2026-11-29: trivial_exempt（外层循环 /goal /loop 驱动传 True）—— 批处理里
    # 的短任务文案是任务不是闲聊，命中 trivial 判据也保留完整工具面与轮次预算。
    if not is_subagent and not trivial_exempt and _is_trivial_prompt(task_description):
        logger.info(
            f"P0 trivial 短路: prompt={str(task_description or '')[:40]!r} "
            f"→ 单轮 LLM 回（跳过工具循环）"
        )
        ctx._trivial_shortcut = True
        ctx.max_iterations = 1
        ctx.max_steps_per_round = 1
        ctx.disallowed_tools = [
            "execute_shell",
            "execute_python",
            "write_file",
            "edit_file",
            "read_file",
            "list_dir",
            "search_files",
        ]

    chain = build_default_chain()
    if agent:
        chain.bind_agent(agent)

    # 先设置 _chain，再执行 on_start（中间件可能需要访问 chain）
    ctx._chain = chain
    await chain.on_start(ctx)

    # 2026-11-07 C: 工具可用性预检 — 全挂时走 FallbackHandler ASK_USER 弹窗,
    # 用户挑方案后早退 (让用户带着方案重跑), 不闷头跑 10 轮全失败。
    # 子代理跳过 (工具面收窄 by design); 关闭开关 XIAOLEI_TOOL_PREFLIGHT=0。
    _pre = await _preflight_tool_availability(ctx, task_description, is_subagent)
    if _pre is not None:
        return _pre

    # 子代理空闲看门狗: 记录最近活动时间 (LLM回复/工具结果/phase推进/mailbox),
    # 轮末检查距上次活动是否超过 _SUBAGENT_IDLE_TIMEOUT → idle timeout 掐断。
    if ctx._is_subagent:
        _touch_agent_activity(ctx)

    # Session 初始化 — 将本轮对话的关键结果持久化为文件
    try:
        from core.memory.session_manager import get_session_manager

        _session_mgr = get_session_manager()
        created_sid = _session_mgr.create_session(task_description)
    except Exception as e:
        logger.debug(f"Session init skipped: {e}")
        created_sid = None

    # 修复(c): 标准 session 状态机接入运行路径 —— 用 StandardSessionDB 记录
    # turn 状态（Running）与 parent 继承，供跨轮次/生命周期追踪。不破坏
    # 上面的文件式 session_manager，只并行记录到标准 SQLite。
    try:
        _sid0 = getattr(ctx, "_session_id", None) or created_sid or os.urandom(6).hex()
    except Exception:
        _sid0 = os.urandom(6).hex()
    # 2026-10-27: 先把 id 钉住再登记 —— 登记失败也不许 id 漂（否则消息/痕迹
    # 会落到一个 SQLite 里不存在的随机 id 上，续接彻底找不到）。
    ctx._session_id = _sid0
    _registered = _register_session_row(_sid0, _task_safe)
    # C10 (2026-11-18): agent 流水不再写 SQLite `sessions` 表 ——
    # `reclaim_stale_running()` 回收随之退役：agent 侧已无 running 行可回收
    # （web 桥 / 老会话行不归 agent 流水管）。回滚 = 恢复旧块:
    #     StandardSessionDB().reclaim_stale_running() 主代理路径幂等回收一次。
    if _registered:
        print(f"    \033[36m◇ Session {_sid0[:16]}... → running\033[0m")
    else:
        print(
            f"    \033[33m◇ Session {_sid0[:16]}... 登记失败（痕迹在 runs/{_sid0}/，-c 清单可能看不到）\033[0m"
        )

    prefix = _get_prefix(agent)

    # ── 规划阶段（默认关闭 — 纯 ReAct 对齐 deepseek/OpenCode；plan 是"制定固定步骤"
    # 的负载，小雷版任务都是临时决定的，主路 use_plan=False 不生成 plan）──
    # 2026-10-26 撤销"续接恢复 plan"：plan 本身关着，落盘/恢复的是空 plan 无意义。
    # 接续只靠 会话全量 + 工具结果存档 + todo(write_todos), 对齐 OpenCode。
    # generate_plan 本体保留（死代码, 主路不调）, 仅 use_plan=True 时才生成。
    from core.multi_agent_v2.tools.tool_registry import get_tool_registry

    ctx.plan = await generate_plan(ctx.task_description, ctx) if use_plan else None
    if ctx.plan:
        display_plan(ctx, prefix=prefix)
    else:
        print(f"{prefix}    \033[2m◇ 纯 ReAct 模式（无 plan）\033[0m")

    # ponytail: TaskProgress 统一追踪，替代旧版 update_step_status
    ctx.task_progress = TaskProgress(ctx)
    if ctx.plan:
        ctx._progress_tool_snapshot = 0

    # 对话历史持久化：每轮保存。每个 run_react 用独立 session ID
    # C10 (2026-11-18): sessions-JSON 壳退役 —— 停写会话 JSON 壳, bootstrap 读也停。
    # JSONL 账本（conversation_ledger）是会话流水（含子代理会话）唯一真相源；
    # 跨回合回放走账本侧注入（`_maybe_restore_memory_block` → restore_session, C4）；
    # 壳文件只留作老会话兼容读口（task_continuation 兜底链末位），不再新建/更新。
    # （旧 C6 注记: 此壳原是运行时内存历史的 bootstrap, C10 起整体退役。）
    _sid = getattr(ctx, "_session_id", None) or os.urandom(6).hex()
    ctx._session_id = _sid
    _load_session_history(ctx, task_description, "")  # C10 墓碑 (no-op), 签名保留

    # 环境即记忆 (2026-10-27): 落"原任务锚" —— runs/<sid>/task.md。
    # 只写一次（幂等）: 续接/重跑都不能改写原任务，否则"到底要做什么"会漂。
    # 子代理不建（每个子代理都建会让人工目录爆炸；且子代理任务不是"用户的活"）。
    try:
        if not getattr(ctx, "_is_subagent", False):
            from core.memory import run_state as _rs_init

            _rs_init.init_run(task_description, _sid)
    except Exception:
        pass

    # M8: 用户任务落 SQLite 消息表 (best-effort 入口, 子代理/主代理同一路径)。
    # C9 (2026-11-17) SQLite 停写后, 账本是唯一落盘点; C11 (2026-11-18, 10:32 现场):
    # user 条目从"任务收口处落"改到**任务开头发** —— 旧写法 10:32 会话的 user 行
    # (10:32:00 任务) 排在 10:35:08 收口处, 账本时序倒挂, 翻账本看着像"最后才提问"。
    # 不再往 conversation_history 播种合成 user 消息 —— 用户原话在
    # conversation_ledger 账本, 需要时 search_history 翻。
    # 2026-10-27 根治: 入参 task_description 在调用方类型未钉死时可能是 int/dict/
    # 其它 (真实现场 51e023dc33f1 KeyError: slice(None, 500, None) — 某调用点传了
    # 非 str, 下方 [:500]/[:200] 切 slice 时炸, 栈被截断无 traceback 无法定位)。
    # 这里用函数入口已统一转好的 _task_safe, 永不炸, 主循环收不到 KeyError。
    _sqlite_log_message(ctx, "user", _task_safe, {"task": _task_safe[:200]})
    # C11: 账本 user 条目开头发 (flag 让收口点知道"已经落过", 不再补第二份)
    # 记账真相: 记**用户原始输入** — goal 续跑会改写 task_description,
    # _raw_user_input 在 L6613 已固定为原文 (与收口点 raw_input 同口径)。
    try:
        _lg_task_entry = str(getattr(ctx, "_raw_user_input", "") or _task_safe)
        if _lg_task_entry:
            from core.memory.conversation_ledger import append_entry as _lg_user

            _lg_user(
                str(getattr(ctx, "user_id", "") or "") or "default_user",
                _sid,
                "user",
                _lg_task_entry,
                task=_lg_task_entry[:200],
                full=True,
            )
            ctx._user_entry_ledgered = True
    except Exception:
        pass

    def _save_history():
        # C10 (2026-11-18): sessions-JSON 壳停写 —— no-op（签名/挂接保留：
        # _persist_run_state 取消路径仍经 ctx._save_history_fn 调用它）。
        # 跨回合回放已由 JSONL 账本承担。回滚 = 恢复旧体
        # (json.dump(ctx._conversation_history[-30:] → ~/.xiaolei/sessions/<sid>.json))。
        return

    # 环境即记忆 (2026-10-27): 暴露给 _persist_run_state —— 取消路径走不到正常收尾,
    # 兜底时要用它把会话 JSON 补写出来（否则续接回放是空的）。
    # C10: 壳停写后此挂接变成 no-op（保留形状，取消路径调用不炸）。
    ctx._save_history_fn = _save_history

    # ── 全量对话账本（Hermes 模式）──
    # session.json 只留最近 30 条、STM 会被压缩撕页，历史细节从这里翻回来。
    # append-only：每次 LLM 有产出（思考/工具/回答）就落一条，永不删改。
    def _ledger_log(
        role: str, content: str, tool: str = "", tool_success=None, tool_args: str = ""
    ):
        try:
            from core.memory.conversation_ledger import append_entry

            _uid = str(getattr(ctx, "user_id", "") or "") or "default_user"
            append_entry(
                _uid,
                _sid,
                role,
                content,
                task=_task_safe[:200],
                tool=tool,
                tool_success=tool_success,
                tool_args=tool_args,
                full=True,
            )
            # 同时写入 SQLite 消息表 (M8: append-only + 永不抛, 失败只 debug)
            _tool_data = None
            if tool:
                _tool_data = {
                    "tool_name": tool,
                    "success": tool_success,
                    "args": tool_args,
                }
            _sqlite_log_message(ctx, role, content, _tool_data)
        except Exception:
            pass

    def _ledger_log_final_answer():
        """最终回答只落账一次 (内容变化才落)。

        治"同一 final_answer 在 4 个收尾出口重复落账 4 份"(echo hello 会话
        实测 4 连)。后续若答案被精修(内容变化)则再落一份, 不丢信息。
        """
        _fa = str(getattr(ctx, "final_answer", "") or "")
        # 2026-12-19 (0fa9f012 根因②): LLM 全后端不可用时的 `[LLM_MOCK]`
        # 占位句不许落账成"assistant 最终回答" — 它是没拿到真实回复的信号。
        # 拒收后走机械兜底 (下方 tool_results / last_reply 提取), 用户看到真话。
        if _is_mock_reply(_fa):
            _fa = ""
            ctx.final_answer = ""
            logger.warning(
                "_ledger_log_final_answer: final_answer 是 [LLM_MOCK] 占位, 拒收并清空, 走兜底链"
            )
        if not _fa or _fa == getattr(ctx, "_final_answer_ledgered", None):
            return
        _ledger_log("assistant", _fa)
        ctx._final_answer_ledgered = _fa
        # P1 (2026-10-18 体检): 解析后"结果行"落库 — 治 52% assistant 行丢 LLM
        # 原文 (record_message 在原始响应层落账, 拿到的是 choices JSON / done)。
        # 这里 ctx.final_answer 已是解析后的最终文本, 补落一条 role=assistant 结果行
        # + 回填 model (从 router 取)。不动既有流水行 (append-only)。永不抛。
        try:
            from core.memory.session_db_standard import StandardSessionDB

            _sid = str(
                getattr(ctx, "_session_id", None)
                or getattr(ctx, "session_id", None)
                or ""
            )
            if _sid:
                _model = ""
                try:
                    from core.engine.llm_backend import get_llm_router

                    _model = get_llm_router().get_model() or ""
                except Exception:
                    pass
                # P3-遗留1: 回填 input_tokens（从 ctx.last_usage 或挂载）
                _tokens_in = 0
                try:
                    _u = getattr(ctx, "last_usage", None)
                    if _u is None:
                        _u = getattr(ctx, "_last_usage", None)
                    if _u is not None:
                        _tokens_in = int(
                            getattr(_u, "prompt_tokens", 0)
                            or getattr(_u, "input_tokens", 0)
                            or 0
                        )
                except Exception:
                    _tokens_in = 0
                StandardSessionDB().record_result(
                    _sid, _fa, model=_model, input_tokens=_tokens_in
                )
        except Exception:
            pass

    async def _audit_answer_quality() -> str:
        """交付质检 + 收尾（单一入口）。

        返回:
          "off"  → 质检门未启用，或没有待审正文 → 调用方按原逻辑收尾
          "pass" → 已审且通过，本函数已设好 exit_reason/interrupted → 调用方 break
          "fail" → 本轮不过、已注入催改并清 interrupted → 调用方 continue

        Why 抽出函数（2026-11-09 四轮）: stall guard 的 accept 分支原先自己
        `break`，把轮末这段质检整个绕过（只读 explore 子代理的正文就是这样
        溜出去的）。抽成函数后两条收尾路径共用同一份判定，不再各写一套。

        2026-11-11: 验证门弹窗态 (预算用尽) 必须**在 LLM 调用之前** off ——
        红验证器是归因, 质检 PASS 不许把 verification_* 洗成
        completed_with_answer, 质检 FAIL 不许洗成 quality_check_failed,
        更不许烧一次无意义的质检 LLM (口径一致性, 与 qc==0 守卫对齐)。
        """
        if getattr(ctx, "_verification_blocked", False):
            # 2026-11-11: 验证门弹窗态 — 正文是「验证未过」的如实陈述, 质量验收
            # 无意义且必须零调用 (红验证器是归因)。置位让软收尾提升/收尾兜底
            # 都走「保持 verification_* 归因」路径, 不再过质检 LLM。
            ctx._quality_checked = True
            return "off"
        # 2026-11-29: 「需要您的确认」交接正文是用户动作的占位, 不是交付物 —
        # 质检必须 off。中间件统一把 final_answer 写成 "需要您的确认：..."
        # （编号行不足 2 条时 clarification_options 保持未置位, 见
        # test_regress_clarification_options_popup 负例, 所以只认前缀才不漏）。
        # 现场 0d47ab51: 合法交接（等用户注册/给凭证）被质检 LLM 判「输出是
        # 空占位符」→ quality_check_failed → 外层循环连续 3 轮拉 task_stuck 闸。
        if str(getattr(ctx, "final_answer", "") or "").startswith("需要您的确认"):
            ctx._quality_checked = True
            return "off"
        if not _quality_gate_enabled():
            return "off"
        if not getattr(ctx, "final_answer", None):
            return "off"
        if getattr(ctx, "_quality_checked", False):
            return "off"
        # 质检必须带上任务目标（图纸），否则验收员只能判"像不像完整的东西"，
        # 判不了"跑不跑题"——见 `_ai_quality_check` docstring。
        _q_task = (
            getattr(ctx, "_goal_anchor", "")
            or strip_agent_scaffold(
                str(getattr(ctx, "task_description", "") or "")
            )
            or ""
        )
        # 2026-12-03 Phase0: 规格快照 → QC 逐条对账 + 裁剪留痕确定性门。
        # 快照来自用户原始任务文本（run_react 入口冻结），不是 agent 自写的 todo。
        _spec_snap = getattr(ctx, "spec_snapshot", None)
        # 2026-12-04 P0: spec 跨轮回退检测 — 已落地→缺项在 QC 轮末被检出并注入提醒。
        # 上轮 done ∩ 本轮 missing = regressed，非空则注入【spec 跨轮回退】forced_instructions。
        _spec_prog_now = spec_progress(_spec_snap, _deliverable_text(ctx),
                                       repo_root=os.getcwd())
        _spec_prog_prev = getattr(ctx, "_spec_progress_prev", None)
        if _spec_prog_prev and _spec_prog_prev.get("total", 0) > 0:
            _done_prev = set(_spec_prog_prev.get("done_items", []) or [])
            _missing_now = set(_spec_prog_now.get("missing", []) or [])
            _spec_regress = _done_prev & _missing_now
            if _spec_regress:
                _qc_directive = (
                    f"【spec 跨轮回退】上轮已落地的规格项本轮缺席："
                    f"{', '.join(sorted(_spec_regress))}。\n"
                    "不要从头重读，也不要只换措辞重交；针对上述回退项实质修改交付物。"
                    "禁止仅换措辞重交。"
                )
                ctx.forced_instructions = (
                    f"{ctx.forced_instructions}\n\n{_qc_directive}"
                    if getattr(ctx, "forced_instructions", "")
                    else _qc_directive
                )
        ctx._spec_progress_prev = _spec_prog_now
        _spec_str = ""
        # 2026-12-07 P2: LLM 准则段（供 QC judge / 弹窗核对，kind+origin 标注）
        _spec_criteria = (ctx.spec_snapshot or {}).get("criteria") or []
        if _spec_criteria:
            _crit_lines = []
            for _c in _spec_criteria:
                if not isinstance(_c, dict):
                    continue
                _crit_lines.append(
                    f"- [{_c.get('kind', '?')}/{_c.get('origin', '?')}] {_c.get('value', '')}: {_c.get('quote', '')}"
                )
            _spec_str = (
                _spec_str
                + "\n\n【验收准则（LLM 语义，P2）】\n"
                + "\n".join(_crit_lines)
            )
        # 2026-12-03 Phase1: 历史打回原因带进 QC —— 同一根因反复出现时验收员
        # 直接 FAIL，不再"每次都像第一次审"；有界 ≤8 条。
        _hist = _norm_qc_history(ctx)
        _hist_str = "\n".join(
            f"- 第{h.get('nudge', '?')}次: 根因={h.get('root_cause_category', '')} "
            f"规格={h.get('violated_spec_item', '')} 理由={str(h.get('summary', ''))[:80]}"
            for h in _hist[-8:]
        )
        _feedback = await _ai_quality_check(
            ctx.final_answer,
            task=_q_task,
            evidence=_verification_evidence_for_prompt(ctx),
            spec=_spec_str,
            history=_hist_str,
        )
        if _feedback:
            print(f"{prefix}    \033[1;33m◇ Quality: {_feedback}\033[0m")
            # 2026-12-03 Phase1: 结构化判词 + 根因记忆。解析出根因类别/违反规格，
            # 记入本会话历史（有界 ≤8），供后续轮次 QC 与同根因早停使用。
            _qc_parsed = parse_qc_verdict(_feedback)
            _q_nudged_now = int(getattr(ctx, "_quality_nudges", 0) or 0) + 1
            _qc_parsed["nudge"] = _q_nudged_now
            _qc_history = _norm_qc_history(ctx)
            _qc_history.append(_qc_parsed)
            ctx._quality_feedback_history = _qc_history[-8:]
            ctx._quality_last_parsed = _qc_parsed
            # 同根因累计计数（cross-run 用；不改本会话 3 次预算守卫）
            _cat = _qc_parsed.get("root_cause_category", "") or "其它"
            _spec_item = _qc_parsed.get("violated_spec_item", "")
            _same_root = sum(
                1 for h in ctx._quality_feedback_history
                if h.get("root_cause_category") == _cat
                and h.get("violated_spec_item") == _spec_item
            )
            ctx._quality_root_cause_category = _cat
            ctx._quality_same_root_count = _same_root
            _q_nudged = int(getattr(ctx, "_quality_nudges", 0) or 0)
            if _q_nudged >= 2:
                # 催满 2 次仍不过 → 挂「继续修/收手」弹窗（与验证门/契约门
                # 3 次耗尽挂弹窗同口径, 2026-11-13 58ef4a58 现场: 质检门 2 次耗尽
                # 旧实现直接 interrupted=True 判死, 同会话续接后 retries>=1 又挡住
                # 契约兜底弹窗 → 用户看到"结束但没完成、没弹窗、真的不动了"。
                # 修: 首次耗尽挂弹窗给「继续」机会; 续接通道已用过 (retries>=1)
                # 或子代理 → 照旧如实失败, 不重复弹 (防死循环, 与验证门同红线)。
                _q_first_exhaust = getattr(
                    ctx, "_verification_blocked_retries", 0
                ) < 1 and not getattr(ctx, "_is_subagent", False)
                ctx.exit_reason = "quality_check_failed"
                # 2026-12-10 明细行: 结构化判词四字段（理由/根因/违反规格/要求修复）
                # 全带上，「到底哪里没通过」说清楚；解析不出字段时回落原始判词。
                # 与出口 _mount_quality_check_confirm 共用 _qc_verdict_detail（措辞不漂移）。
                _qc_detail = _qc_verdict_detail(_qc_parsed)
                ctx.last_error = f"质检未通过: {_qc_detail or _feedback[:120]}"
                if _q_first_exhaust:
                    # 弹窗态: 不置 interrupted (那是判死语义), 挂弹窗数据
                    # (core 零 UI, CLI select_option 消费), 保留正文供用户拍板。
                    from core.multi_agent_v2.agents.clarification_options import (
                        PICK_ACTION_ACCEPT_PASS_SPEC,
                    )
                    ctx._verification_blocked = True
                    ctx.clarification_options = [
                        {
                            "label": "放行 spec 缺失（连续 N 轮硬拦仍未通过）",
                            "description": "按本轮交付物收尾；标记 spec 未验证，不作完成凭证",
                            "action": PICK_ACTION_ACCEPT_PASS_SPEC,
                        },
                        {
                            "label": "继续修复质检",
                            "description": f"质检未过: {_qc_detail or _feedback[:120]}，再给一轮机会",
                            "action": "accepted",
                        },
                        {
                            "label": "就此收手",
                            "description": "保留改动，任务标记为未完成",
                            "action": "rejected",
                        },
                    ]
                    ctx.clarification_question = (
                        "交付验收未通过（2 次催改后仍不过），是否继续？"
                    )
                    ctx.interrupted = False
                    logger.warning(
                        f"AI 质检: 连续纠正 {_q_nudged} 次仍未过 → 挂「继续修/收手」弹窗"
                    )
                else:
                    # 续接已用过 / 子代理 → 原如实失败路径 (不弹, 防死循环)
                    ctx.interrupted = True
                    ctx.final_answer = ""
                    logger.warning(
                        f"AI 质检: 连续纠正 {_q_nudged} 次仍未过 → 如实失败 (续接过/子代理不弹窗)"
                    )
                # 结论落账本（2026-11-09）：验收是失败的成因之一，事后排查
                # 要能翻到"谁判的、判词是什么"，不能只在内存 ctx 上。
                _ledger_log(
                    "system",
                    f"交付验收未通过（已催改 {_q_nudged} 次）: {_feedback}",
                    tool="quality_gate",
                    tool_success=False,
                    tool_args=str(_q_task)[:200],
                )
                return "fail"
            ctx._quality_nudges = _q_nudged + 1
            ctx._quality_last_feedback = str(_feedback)
            # 2026-11-20: 判词必须进模型下一轮 prompt。旧实现只写 _quality_last_feedback
            # （全仓零消费者的死变量）+ 注释谎称「模型下轮会看到提示」→ 模型拿不到任何
            # 改的线索，盲跑下一轮、重复几乎相同的正文 → 三连 FAIL 耗尽预算
            # （超级玛丽「游戏对象」现场：3 次判词几乎逐字相同，"输出只是询问用户选方案"）。
            # 走既有打回通道 forced_instructions：on_llm_invoke 每次 LLM 调用注入
            # system（:4110）+ user（:4248），下一轮模型才真正看到判词并针对修改。
            # 2026-12-03 Phase1: "先复述再动手" —— 旧版只催"实质修改"，agent
            # 换措辞重交；现在强制先用 2-3 句复述为什么被打回、违反哪条规格、
            # 根因是什么，再写修复动作。判词让被用上，不只是被看到。
            _rc_hint = (
                f"根因类别={_cat}；" if _cat else ""
            ) + (
                f"违反规格={_spec_item}；" if _spec_item else ""
            )
            _fix_hint = (
                f"要求修复={_qc_parsed.get('required_fix', '')}；"
                if _qc_parsed.get("required_fix") else ""
            )
            _qc_directive = (
                f"【交付验收打回 · 第 {_q_nudged + 1} 次】上轮质检判定: {_feedback}\n"
                f"{_rc_hint}{_fix_hint}\n"
                "【先复述再动手】动手前先用 2-3 句写清楚：上轮为什么没过、违反哪条"
                "规格、根因是什么；然后再写修复动作。不许跳过复述直接换措辞重交。\n"
                "针对上述问题实质修改：不许重复上轮正文、不许只换措辞；"
                "若问题在交付文件里，先 read_file 核对并修好文件内容，再重述交付。"
            )
            ctx.forced_instructions = (
                f"{ctx.forced_instructions}\n\n{_qc_directive}"
                if getattr(ctx, "forced_instructions", "")
                else _qc_directive
            )
            logger.info(f"质检未通过, 判词已注入下轮 prompt: {str(_feedback)[:120]}")
            # 关键: 保留 final_answer（下一轮文本回复会复用/重定稿），
            # 只清本轮已审标记，让下轮轮末质检块对**修正后的正文**重审；
            # 同时解除 interrupted，继续循环。
            # （旧实现这里 `ctx.final_answer = ""` + `_quality_checked = True`
            #   → 下轮定稿链把旧正文收回成 final_answer，质检再也拦不住，
            #   假完成溜出去。demo6 实跑暴露。）
            ctx.interrupted = False
            ctx._quality_checked = False
            return "fail"
        # 质检 PASS：带正文正常收尾
        if getattr(ctx, "_quality_nudges", 0):
            # 只有"催改过才通过"值得留痕；一次过的不刷账本。
            _ledger_log(
                "system",
                f"交付验收通过（经 {ctx._quality_nudges} 次催改）",
                tool="quality_gate",
                tool_success=True,
                tool_args=str(_q_task)[:200],
            )
        _ledger_log_final_answer()
        ctx.exit_reason = "completed_with_answer"
        ctx.interrupted = True
        # 记下"本轮正文已过验收"：收尾阶段的软收尾提升据此去重，
        # 避免同一段正文被验收两次（每次都是一次真 LLM 调用）。
        ctx._quality_checked = True
        return "pass"

    # 2026-11-11: 验证/契约门预算用尽挂弹窗后必须**停循环**（`_verification_blocked`
    # 但我们刻意不置 `interrupted=True` —— 那是"判死"语义，弹窗态等用户拍板）。
    # 少了这一条，弹窗挂上后循环照跑，每轮 gate 都重复挂一次 → 白烧 max_iterations 轮 LLM。
    # 2026-11-18 方案 A: 轮次耗尽时若 goal-round 续轮还活着(产出型+无交付物+
    # 文本不算答案), 不在此处退出, 让续轮指令继续推进; 有硬顶防无限跑。
    while (
        not ctx.interrupted
        and not getattr(ctx, "_verification_blocked", False)
        and (ctx.react_depth < ctx.max_iterations or _goal_round_active(ctx))
    ):
        round_idx = ctx.react_depth + 1
        print(f"\n[DEBUG-ROUND] ▶ 第 {round_idx} 轮开始 | react_depth={ctx.react_depth} | max_iterations={ctx.max_iterations}")
        # ── 每轮步骤限制 ──
        steps_in_round = 0
        max_steps = getattr(ctx, "max_steps_per_round", _MAX_STEPS_PER_ROUND)

        # 墙钟预算 75% → 强推收尾（只推一次）。放在轮初，不打断正在进行的步骤。
        _wrapup = _budget_wrapup_nudge(ctx)
        if _wrapup:
            ctx.forced_instructions = (
                f"{ctx.forced_instructions}\n\n{_wrapup}"
                if getattr(ctx, "forced_instructions", "")
                else _wrapup
            )

        if not prefix:
            bar = "─" * 30
            print(
                f"\n  \033[1;37m◇ \033[0m\033[2mRound {round_idx}/{ctx.max_iterations} (max {max_steps} steps/round) {bar}\033[0m"
            )

        # M6 轮初 checkpoint: 子代理在轮开始即落盘 rounds_done（= 已完成的轮数）。
        # 轮末 checkpoint 只在整轮完成后才写；若 hard-timeout 在本轮中途触发，
        # 轮末 checkpoint 从未执行 → metadata["rounds_done"] 缺失 → partial 读 0。
        # 轮初写点保证"已完成 N 轮、正在做第 N+1 轮"这个事实不丢，
        # hard-timeout / 异常路径读 session.metadata["rounds_done"] 时拿到正确值。
        # 纯 best-effort：失败不阻断主循环。
        if getattr(ctx, "_is_subagent", False):
            try:
                from .subagent.spawn import persist_subagent_checkpoint as _persist_m6

                _persist_m6(
                    str(
                        getattr(ctx, "session_id", "")
                        or getattr(ctx, "_session_id", "")
                        or ""
                    ),
                    rounds_done=ctx.react_depth,
                    steps_done=len(getattr(ctx, "tool_results", None) or []),
                )
            except Exception:
                pass

        if hasattr(ctx, "_fi_consumed"):
            delattr(ctx, "_fi_consumed")

        if ctx.plan:
            display_plan(ctx, prefix=prefix)

        # 步骤内检查：计划是否已完成
        if ctx.plan and all(s.status == "done" for s in ctx.plan):
            # 验证：产出型任务必须有 file_written 能力。
            # ponytail: 不信单一启发式（deepseek 精神）— 任务级关键词 + 步骤级工具绑定/描述动词，
            # 三重判定任一命中即视为产出型（真实测试："加一个人机对决功能"漏判 → 零交付假完成）
            _task = _classification_task(ctx)
            _need_output = _production_hits_unnegated(_task) or any(
                (set(s.tool_names or []) & {"write_file", "edit_file"})
                or any(
                    kw in (s.description or "")
                    for kw in (
                        "实现",
                        "设计",
                        "开发",
                        "编写",
                        "制作",
                        "添加",
                        "修改",
                        "生成",
                        "创建",
                    )
                )
                for s in ctx.plan
            )
            _has_output = any(
                c.kind == "file_written"
                for c in getattr(ctx, "task_progress", None)
                and ctx.task_progress.completed_capabilities
                or []
            )
            if _need_output and not _has_output:
                _last = ctx.plan[-1]
                _last.status = "pending"
                ctx.forced_instructions = (
                    f"⚠️ 所有步骤已标记完成，但实际没有创建任何文件！"
                    f"请立即 write_file 完成最终产出：{_last.description[:60]}"
                )
            else:
                # 写完交付物但还没 observe 验证 → 强制验证，不立即结束
                _written_path = next(
                    (
                        c.metadata.get("path")
                        for c in (
                            ctx.task_progress.completed_capabilities
                            if hasattr(ctx, "task_progress")
                            else []
                        )
                        if c.kind == "file_written" and c.metadata.get("path")
                    ),
                    "",
                )
                if (
                    _has_output
                    and not (
                        getattr(ctx, "_deliverable_verified", False)
                        or _check_deliverable_verified(ctx, _written_path)
                    )
                    and _written_path
                ):
                    _v_attempts = getattr(ctx, "_deliverable_verify_attempts", 0) + 1
                    ctx._deliverable_verify_attempts = _v_attempts
                    if _v_attempts <= 3:
                        ctx.forced_instructions = (
                            f"⚠️ 交付物已写入：{_written_path}，但尚未验证。"
                            "请先 observe 验证再结束：\n"
                            f"1. read_file 读取 {_written_path} 检查内容完整性\n"
                            "2. 可运行的程序/游戏用 execute_python/execute_shell 运行验证\n"
                            "3. 确认无误后输出最终结果；有 bug 则用 edit_file 修复"
                        )
                        continue  # 继续循环让 agent 验证，不结束
                # 已验证 或 多次催验仍不验（≥3 次）→ 放行完成
                ctx.forced_instructions = ""
                print(f"{prefix}    \033[32m◇ All steps complete\033[0m")
                ctx.interrupted = True
                ctx.exit_reason = "plan_completed"
                # 2026-10-23: plan 完成分支以前直接 break，绕过了统一完成门。
                # 任务明说必需文件/测试、或主代理刚汇总完子代理结论时，这里必须
                # 再拦一次，给模型补齐/抽查的机会（否则只能在收尾处如实判失败）。
                _pc, _ = _completion_contract_gate(ctx)
                # 2026-11-11: 弹窗态 (_verification_blocked) 不再跑后续"继续"门 ——
                # 否则它返回 True 会把刚挂上的 exit_reason 抹成 ""，弹窗数据虽在
                # 但归因要等收尾兜底再补一次 (多绕一圈, 白跑一轮)。
                if not _pc and not getattr(ctx, "_verification_blocked", False):
                    _pc, _ = _subagent_verification_gate(ctx)
                if _pc:
                    ctx.interrupted = False
                    ctx.exit_reason = ""
                    continue
                # 2026-11-09 第 10 轮：plan_completed 也带正文（final_answer 已设），
                # 旧代码直接 break 绕过质检。这里同样先过 _audit_answer_quality()。
                _pc_audit = await _audit_answer_quality()
                if _pc_audit == "fail":
                    continue
                _ledger_log_final_answer()
                break

        # ── 步骤循环：LLM → 工具 → 检查 ... 直到步骤耗尽或完成 ──
        while steps_in_round < max_steps and not ctx.interrupted:
            step_idx = steps_in_round + 1
            if not prefix:
                # LLM 调用前先占位显示步骤 (调用后被 Think 行 \r 原地覆盖, 不再多占一行)
                print(
                    f"    \033[2mStep {step_idx}/{max_steps} ⋯\033[0m",
                    end="\r",
                    flush=True,
                )

            steps_in_round += 1

            # LLM 调用
            _t0 = time.monotonic()
            # 2026-11-09: LLM 轮起行落账本 (只写 conversation_ledger, 不进 SQLite)
            _llm_round_ledger(ctx, "invoking", step=step_idx, round=round_idx)
            hr_start = await chain.on_llm_invoke(ctx)
            _llm_ms = (time.monotonic() - _t0) * 1000
            # 讫行: 模型/ token 取自 ctx.last_usage (llm_backend 本轮刚写)
            _llm_round_ledger(
                ctx,
                "done",
                step=step_idx,
                round=round_idx,
                elapsed_s=round(_llm_ms / 1000.0, 3),
            )
            if not prefix:
                print(
                    f"    \033[2mStep {step_idx}/{max_steps} · Think {_llm_ms/1000:.1f}s\033[0m"
                )
            if hr_start and hr_start.jump_to == "end":
                ctx.interrupted = True
                ctx.exit_reason = "middleware_kill_llm"
                ctx.last_error = hr_start.reason or "中间件终止(think_start)"
                # 2026-12-13: 显式强制终止来源，避免外层误判 waiting_for_user。
                # 不覆盖 ClarificationMiddleware 已置的 user_clarification（真澄清要保留）。
                if getattr(ctx, "waiting_source", None) is None:
                    ctx.waiting_source = "forced_stop"
                # P1.3 2026-12-05: 被杀前校准+落盘 todo 清单 (§2.6 卡住清单不更新)
                _finalize_todos_on_exit(ctx)
                break
            if hr_start and hr_start.jump_to == "retry":
                continue

            # 本步是否真的有工具调用。on_llm_invoke 在"纯文本回复"时不会写
            # _pending_tool_calls（上一轮的已在 on_tool_invoke 开头清空）。
            # 纯文本 = 本轮已结束，必须立刻跳出步骤循环，交给轮末 goal-round /
            # 完成门裁决；否则会把同一段文本重复调用 15 次（DeepSeek 实测：
            # 一个 1 次 search_files 的定位任务，答案第 2 步就已正确，却空转到
            # Step 15/15 才收尾，60~70s、success 还会被 stall guard 判成 false）。
            _step_had_tools = bool(getattr(ctx, "_pending_tool_calls", None))

            # 工具执行前：调用 on_plan_check 进行循环检测
            hr_plan = await chain.on_plan_check(ctx)
            if hr_plan and hr_plan.jump_to == "end":
                ctx.interrupted = True
                ctx.exit_reason = "middleware_kill_plan"
                ctx.last_error = hr_plan.reason or "中间件终止(plan_check)"
                # 2026-12-13: 显式强制终止来源，避免外层误判 waiting_for_user。
                # 不覆盖 ClarificationMiddleware 已置的 user_clarification。
                if getattr(ctx, "waiting_source", None) is None:
                    ctx.waiting_source = "forced_stop"
                _finalize_todos_on_exit(ctx)
                break

            # 工具执行
            hr_end = await chain.on_tool_invoke(ctx)
            if hr_end and hr_end.jump_to == "end":
                ctx.interrupted = True
                ctx.exit_reason = "middleware_kill_tool"
                ctx.last_error = hr_end.reason or "中间件终止(think_end)"
                # 2026-12-13: 显式强制终止来源，避免外层误判 waiting_for_user。
                # 不覆盖 ClarificationMiddleware 已置的 user_clarification。
                if getattr(ctx, "waiting_source", None) is None:
                    ctx.waiting_source = "forced_stop"
                _finalize_todos_on_exit(ctx)
                break

            # 更新 TaskProgress
            _tp = getattr(ctx, "task_progress", None)
            if _tp is not None:
                ctx.task_progress.update()

            # 纯文本回复（无工具调用）= 本轮完成。不要在步骤循环里继续空转；
            # 轮末 goal-round 会判断是最终答案、续轮还是产出型补齐。
            if not _step_had_tools:
                break

            # 修复(T2-a): 工具内 update_goal(complete/blocked) 已置声明标志时，
            # 立即跳出步骤循环交给 _postcondition_gate 裁决——避免同轮内再跑下一 tool
            # 2026-11-09 第 10 轮：早退出前必须先过质检门。
            # 中间件的 plan_completed / subagent_deliverable_complete 设置了 interrupted=True
            # 并带真实 LLM 正文 (final_answer = _plain)，旧代码直接 break 绕过质检。
            # plan 路径（L6484）也可能带正文。统一在 break 之前调用 _audit_answer_quality()：
            #   fail → 继续循环催改；pass/off → 放行 break。
            _early_audit = await _audit_answer_quality()
            if _early_audit == "fail":
                continue  # 质检不过，催改后再来

            if (
                getattr(ctx, "_agent_declared_complete", False)
                or getattr(ctx, "_blocked_streak", 0) >= 3
            ):
                break

            # 步骤内检查：计划是否已完成（plan_completed 路径）
            if ctx.plan and all(s.status == "done" for s in ctx.plan):
                break

        # 每轮完成（步骤循环结束）→ 轮次推进
        ctx.react_depth += 1

        # 环境即记忆 (2026-10-27): 轮末进度快照 → runs/<sid>/{notes.md + meta}。
        # 每轮一次（不是每步），量级等同现有消息落库；失败静默。
        try:
            from core.memory import run_state as _rs_ck

            _rs_ck.checkpoint(ctx)
        except Exception:
            pass

        # 2026-12-17 checkpoint-truth: 每轮全量落客观事实账本 facts.json
        # (含 git 变更/验证结论/工具回执)。开关关闭时 write 直接返回, 行为不变。
        try:
            from core.memory import fact_ledger as _fl_w
            _fl_w.write(ctx)
        except Exception:
            pass

        # ── Inlined ReActDepthMiddleware logic ──
        # Depth check (was in on_llm_invoke)
        # 2026-11-18 方案 A: 深度闸跟着续轮硬顶一起抬, 否则续跑的第 51 轮就被
        # 这道闸掐死 (max_iterations=50 → 旧 max_depth=50)。额度用尽后恢复收尾。
        max_depth = max(30, ctx.max_iterations + _GOAL_ROUND_MAX_EXTENSION)
        if ctx.react_depth > max_depth:
            ctx.interrupted = True
            logger.warning(f"ReAct 深度超过 {max_depth}，终止执行")
        # Consecutive failure tracking (was in on_tool_end)
        if ctx.tool_results:
            last = ctx.tool_results[-1]
            tc = last.get("tool_call", {})
            name = tc.get("name", "")
            if name and not last.get("success"):
                ctx.consecutive_failures[name] = (
                    ctx.consecutive_failures.get(name, 0) + 1
                )
            elif name:
                ctx.consecutive_failures[name] = 0

        # 方案② phase 状态机: 每轮末按 exit_reason 查表推进 phase (纯观测字段,
        # 不改变任何 exit_reason 赋值/守卫行为 — 只"消费"本轮已产生的 reason)。
        # 子代理侧 SubagentSession.phase 由 spawn.py 收尾时从 ctx.phase 同步 (见 spawn)。
        try:
            from core.multi_agent_v2.agents.subagent.phase_machine import (
                PHASE_EXPLORING,
                next_phase,
            )

            ctx.phase = next_phase(
                getattr(ctx, "phase", PHASE_EXPLORING), getattr(ctx, "exit_reason", "")
            )
        except Exception:
            pass

        # 阶段A.2: 轮末 PHASE/ROUND 事件 (与 phase_machine 同点, 主/子代理共走;
        # 外层 try 连 import 一起兜 + emit 内吞 — 轮末热路径绝不炸, 纯旁路)
        try:
            from core.multi_agent_v2.agents.subagent.events import (
                EventKind,
                agent_from_ctx,
                emit,
            )

            _ev_sid, _ev_label, _ev_task = agent_from_ctx(ctx)
            emit(
                EventKind.PHASE,
                _ev_sid,
                _ev_label,
                _ev_task,
                phase=str(getattr(ctx, "phase", "") or ""),
            )
            emit(
                EventKind.ROUND,
                _ev_sid,
                _ev_label,
                _ev_task,
                rounds_done=int(getattr(ctx, "react_depth", 0) or 0),
                steps_done=len(getattr(ctx, "tool_results", None) or []),
                max=int(getattr(ctx, "max_iterations", 0) or 0),
            )
        except Exception:
            pass

        # 方案① interrupt_agent 注入点 (轮末消息边界):
        # 子代理 (挂了 mailbox 的后台 session) 轮末 drain mailbox, 检查到 kind="interrupt" 消息
        # → 置 ctx.interrupted=True (ReAct 主循环 2221 `while not ctx.interrupted` 下轮停步),
        # 记 exit_reason="interrupted_by_agent"。主代理无 mailbox → drain 空, 不受影响。
        # 软打断语义: 只在消息边界 (轮末) 响应, 不跨 LLM 调用中途打断 (对齐 codex interrupt.rs)。
        if getattr(ctx, "session_id", "") and not getattr(ctx, "interrupted", False):
            try:
                from core.multi_agent_v2.agents.subagent import mailbox as _mb_in

                _sid_in = ctx.session_id
                if _mb_in.is_mailbox_session(_sid_in):
                    _msgs = _mb_in.get_mailbox(_sid_in).drain()
                    if _msgs and getattr(ctx, "_is_subagent", False):
                        # 子代理空闲看门狗: mailbox 有消息到达 (interrupt / followup) 也视为活动
                        _touch_agent_activity(ctx)
                    if any(m.kind == "interrupt" for m in _msgs):
                        ctx.interrupted = True
                        ctx.exit_reason = "interrupted_by_agent"
            except Exception:
                pass

        # 子代理空闲看门狗: 轮末检查距上次活动是否超过 idle 阈值 → 掐断。
        # 只看 ctx._is_subagent=True 且未置 final_answer 的收尾前阶段, 防误伤收尾轮。
        if (
            getattr(ctx, "_is_subagent", False)
            and not getattr(ctx, "interrupted", False)
            and not getattr(ctx, "final_answer", None)
        ):
            try:
                _idle_for = time.monotonic() - getattr(
                    ctx, "_last_activity_ts", time.monotonic()
                )
                if _idle_for > _SUBAGENT_IDLE_TIMEOUT:
                    logger.warning(
                        f"Subagent idle timeout: {_idle_for:.1f}s 无活动 (阈值 {_SUBAGENT_IDLE_TIMEOUT}s)"
                    )
                    ctx.interrupted = True
                    ctx.exit_reason = "subagent_idle_timeout"
                    ctx.last_error = (
                        f"子代理空闲超时 ({_idle_for:.0f}s > {_SUBAGENT_IDLE_TIMEOUT}s)"
                    )
            except Exception:
                pass

        # M6: 子代理轮末/空闲增量落盘 — phase + 轮次 + idle 态即时写进
        # SubagentSession JSON。进程中途被 kill 时, JSON 停在"最后一轮进度"
        # (而非 create 时的 pending), 下次启动由 types._reclaim_if_stale 按 TTL 收敛终态。
        if getattr(ctx, "_is_subagent", False):
            try:
                from .subagent.spawn import persist_subagent_checkpoint

                _idle_exit = getattr(ctx, "exit_reason", "") == "subagent_idle_timeout"
                # 步骤级断点: 已读文件清单落 metadata, 中途掐断时主代理据此接上已完成探查 (方案②粒度洞)
                persist_subagent_checkpoint(
                    str(
                        getattr(ctx, "session_id", "")
                        or getattr(ctx, "_session_id", "")
                        or ""
                    ),
                    phase=getattr(ctx, "phase", None),
                    rounds_done=ctx.react_depth,
                    steps_done=len(getattr(ctx, "tool_results", None) or []),
                    state="idle_timeout" if _idle_exit else None,
                    error=(ctx.last_error if _idle_exit else None),
                    exit_reason=str(getattr(ctx, "exit_reason", "") or ""),
                    files_touched=_touched_file_paths(ctx),
                    files_touched_split=_touched_file_split(ctx),
                )
            except Exception:
                pass

        # ── 反完成度表演门（在统一完成门之前）：门 2-4 ──
        # 门 2: 测试证据绑定 —— 新源码需有对应新测试
        _te_blk, _te_reason = _test_evidence_gate(ctx)
        if _te_blk:
            if getattr(ctx, "interrupted", False):
                break
            continue
        # 门 3: write_todos 完成证据 —— completed todo 需工具证据
        _wt_blk, _wt_reason = _write_todos_evidence_gate(ctx)
        if _wt_blk:
            if getattr(ctx, "interrupted", False):
                break
            continue
        # 门 4: QualityAgent 独立质检 kick-back —— 独立 QC 不过不放行
        _qa_blk, _qa_reason = _quality_agent_gate(ctx)
        if _qa_blk:
            if getattr(ctx, "interrupted", False):
                break
            continue

        # ── 统一完成门：三路检查后决定是否退出 ──
        # 合并原 5 处分散逻辑：
        #   1. tool 内 observe (write_file 后自动验证) → 在 tool handler 内部完成
        #   2. plan 完成门 → 检查交付物是否齐
        #   3. 轮末完成门 → 产出型任务必须真有文件
        #   4. stall guard → 连续阻塞拦截
        #   5. P0-prodgate → 无交付物拒绝完成
        # gate 返回 (should_continue, reason), True=继续循环 (docstring :735; 与 :2725 调用点一致):
        # interrupted=True 的终态类拒收 (stall/zero_deliverable) → break;
        # 重试类拒收 (data_reference_missing 等) → 必须 continue 让下一轮 on_llm_invoke
        # 消费 forced_instructions, 否则纠正指令永远进不了 LLM (35b09774 极性反转)。
        # 守卫: tests/regress/test_regress_postcondition_gate_retry_continue.py
        _should_continue, _reason = _postcondition_gate(ctx)
        if _should_continue:
            if getattr(ctx, "interrupted", False):
                break
            continue

        # ── 无进展硬保护（每轮独立检查，不依赖 idle 块入口）──
        # 轮差=距上次步骤推进的轮数（主判据：每轮检查，空转/假活动都无法规避 —
        # stuck 只在 on_tool_end 更新会被空转冻结，idle 会被假活动重置，真实测试均已复现）；
        # stuck/idle 保留为并列判据。任一 ≥6 且交付物未写出 → blocker 式收尾（保存断点）
        if not getattr(ctx, "final_answer", None):
            _tp_guard = getattr(ctx, "task_progress", None)
            _stuck = _tp_guard.stuck_counter if _tp_guard else 0
            _idle_guard = getattr(ctx, "consecutive_idle_rounds", 0)
            _round_gap = ctx.react_depth - getattr(ctx, "_last_step_progress_round", 0)
            # ponytail: 纯 read_file 不能算"实质进展"——agent 读了 N 次同一文件不写不改是典型空转
            # 重新计算 _real_progress_gap：只看有 file_written/edit_file 的轮次
            _last_real_progress_round = getattr(ctx, "_last_real_progress_round", None)
            if _last_real_progress_round is None:
                _last_real_progress_round = 0
            # 追踪 file_read 路径，防止同一文件重复读取
            if not hasattr(ctx, "_read_file_paths"):
                ctx._read_file_paths = {}
            # 2026-12-13 修复: "执行失败"不等于"空转", 不得因此强制退出。
            # 旧实现无条件把"同一文件读>1次 / 重复搜索"判成空转并清掉本轮进展;
            # 工具执行失败(如 edit old_string 未命中)后 agent 重读定位是正常试错,
            # 却被这条规则累积成 stall → 强制终止。
            # 新口径: 本轮只要有任何"成功工具调用"(读/写/shell/搜索都算)即为有进展;
            #        重复读/重复搜索仅告警, 不再清零进展。熔断只针对"完全无工具调用"
            #        的空转(_idle_guard)及"连续多轮无 write_file"(no_write_file_fallback)。
            # 开关 XIAOLEI_STALL_FAIL_NOT_IDLE=0 回滚旧口径。
            _fail_not_idle = (
                os.environ.get("XIAOLEI_STALL_FAIL_NOT_IDLE", "1").strip().lower()
                not in ("0", "off", "false", "no")
            )
            _has_real_progress = bool(
                _tp_guard and _tp_guard.new_capabilities_this_round
            ) if _fail_not_idle else False
            if _tp_guard:
                # 旧口径兼容: 只有 file_written 才算实质进展
                if not _fail_not_idle and any(
                    c.kind == "file_written"
                    for c in (_tp_guard.new_capabilities_this_round or [])
                ):
                    _has_real_progress = True
                # 重复读同一文件 → 告警; 新口径下不清进展(失败后重读属正常试错)
                for c in _tp_guard.new_capabilities_this_round or []:
                    if c.kind == "file_read":
                        _path = c.metadata.get("path", "")
                        if _path:
                            ctx._read_file_paths[_path] = (
                                ctx._read_file_paths.get(_path, 0) + 1
                            )
                            if ctx._read_file_paths[_path] > 1:
                                if _fail_not_idle:
                                    logger.warning(
                                        f"Stall Guard: '{os.path.basename(_path)}' 已读 "
                                        f"{ctx._read_file_paths[_path]} 次（失败重试/读回确认，不计空转）"
                                    )
                                else:
                                    _has_real_progress = False
                                    logger.warning(
                                        f"Stall Guard: '{os.path.basename(_path)}' 已读 {ctx._read_file_paths[_path]} 次，"
                                        "无写入进展 → 计入 stall 检测"
                                    )
                # T8-4: 同 query web_search 重复 → 新口径仅告警, 不清进展
                if _track_search_repeats(ctx, _tp_guard.new_capabilities_this_round):
                    if not _fail_not_idle:
                        _has_real_progress = False
            if _has_real_progress:
                _last_real_progress_round = ctx.react_depth
                ctx._last_real_progress_round = _last_real_progress_round
            _real_round_gap = ctx.react_depth - _last_real_progress_round
            _td_guard = _classification_task(ctx)[:300]
            # M6 压测修复(2026-09-23): 续接任务不再无条件强制产出型 — 旧逻辑
            # `or _goal_resumed` 让查询类任务 (如"解释一下某某") 被误杀一次后,
            # 续接永远被逼交文件, 交不出 → 再 idle_round_limit → 再杀 (循环)。
            # 现在: 只有"原始任务本身是产出型"才随续接保留产出门。
            _raw_guard = str(
                getattr(ctx, "_raw_user_input", "") or ctx.task_description or ""
            )[:300]
            # 2026-11-11: 否定语境过滤同源 — 「不要改写」类任务不再被产出门逼交文件。
            _resume_prod = getattr(
                ctx, "_goal_resumed", False
            ) and _production_hits_unnegated(_raw_guard)
            _prod_guard = _production_hits_unnegated(_td_guard) or _resume_prod
            # ponytail: Stall Guard 不应因"历史上写过交付物"就永久关闭。
            # _deliverable_verified 在第一次 QA 通过后永 True，但 LLM 可能仍在
            # 反复 fetch_url/edit_file（如百度热搜场景 20+ 轮空转）。
            # 修复：只有"本轮刚写 + 刚验证"才算有效交付物，否则 Stall Guard 继续守护。
            _wrote_this_round = bool(
                _tp_guard
                and any(
                    c.kind == "file_written"
                    for c in _tp_guard.new_capabilities_this_round
                )
            )
            _deliv_guard = (
                getattr(ctx, "_deliverable_verified", False) and _wrote_this_round
            ) or _has_real_deliverable(ctx)
            # 刀6 (2026-10-11): 探查型无产出强制收尾 — 早于 idle_round_limit 的"逼产出"步。
            # 产出型任务反复探查 (execute_shell/search_files/read_file ≥8 次) 仍 0 次 write_file
            # 且连续多轮无实质进展 → 注入 forced_instructions 逼 LLM 立即写交付物;
            # 有界 ≤2 次, 超限后由下方 idle_round_limit 兜底收尾 (不破坏现有逻辑)。
            if (
                _prod_guard
                and not _deliv_guard
                and _force_finish_if_explore_no_write(ctx)
            ):
                continue
            # 兜底: 产出型任务连续 5 轮无 write_file 成功 → 强制收尾
            # (LLM 只读旧文件/探查, 不写新文件时, A 的正向门依赖 write_file 不触发, 需强制兜底)
            if _prod_guard and not _deliv_guard:
                _wrote_fb = bool(getattr(ctx, "_wrote_this_round", False))
                if _wrote_fb:
                    ctx._no_write_streak = 0
                else:
                    ctx._no_write_streak = getattr(ctx, "_no_write_streak", 0) + 1
                if ctx._no_write_streak >= 5:
                    ctx.interrupted = True
                    ctx.exit_reason = "no_write_file_fallback"
                    logger.info(
                        f"兜底收尾: 连续 {ctx._no_write_streak} 轮无 write_file → 强制收尾"
                    )
                    break
            # 后台委派收口 (2026-10-11): 主代理已派后台 task 但没 wait_agent 收结果 →
            # 注入强制 wait 指令, 早于 idle_round_limit break (与刀6 并列, 同轮不重复注入)。
            if (
                _prod_guard
                and not _deliv_guard
                and not _force_finish_if_explore_no_write(ctx)
            ):
                _force_wait_if_bg_pending(ctx)
            # 熔断阈值: 4→3→2 (查询任务 60-70s/轮 × 2 > 用户等待)
            _STALL_THRESHOLD = 2
            # 2026-12-19 (0fa9f012 根因⑤): 空转墙钟兜底 —— 持续
            # _IDLE_ROUND_WALL_CAP 秒无产出且无工具在飞，提前触碰熔断；
            # 工具在飞时不按空闲窗口判死（对齐 _busy_ref / P1 stallMs）。
            _wall_cap_hit = _idle_wall_capped(ctx)
            # 非生产型任务熔断 (查询型: "查时间", "你好" 等)
            # 原逻辑只检查 _prod_guard, 导致查询任务无界循环
            _guard_hit = (
                _prod_guard
                and not _deliv_guard
                and (
                    _round_gap >= 4
                    or _real_round_gap >= 5
                    or _stuck >= 4
                    or _idle_guard >= 4
                    or _wall_cap_hit
                )
            ) or (
                not _prod_guard
                and (_round_gap >= _STALL_THRESHOLD or _idle_guard >= _STALL_THRESHOLD
                     or _wall_cap_hit)
            )
            # 语义调和: 有实质文本则放行给 completed_with_answer
            if _guard_hit and not _prod_guard:
                _last_reply_txt = (getattr(ctx, "_pending_reply", "") or "").strip()
                _ongoing_now = bool(_PENDING_INTENT_RE.search(_last_reply_txt[:200]))
                _exempt_now = bool(_last_reply_txt) and not _ongoing_now
                if _exempt_now:
                    _ex = getattr(ctx, "_exempt_streak", 0) + 1
                    ctx._exempt_streak = _ex
                    if _ex <= 1:  # 查询型任务最多放行 1 轮
                        _guard_hit = False
            if _guard_hit:
                # 2026-12-19 (0fa9f012 根因⑤): 墙钟空转上限先于轮次阈值触碰时，
                # 直接 wall_cap_reached 收尾，不走 nudge/accept（无需逼产出，纯粹
                # 原地空转到点即停）。
                if _wall_cap_hit:
                    ctx.interrupted = True
                    ctx.exit_reason = "wall_cap_reached"
                    ctx.waiting_source = "forced_stop"
                    _ledger_log_final_answer()
                    logger.info(
                        f"Stall guard: idle wall cap {_IDLE_ROUND_WALL_CAP}s "
                        f"(_last_activity_ts={getattr(ctx,'_last_activity_ts',None)}) → wall_cap_reached"
                    )
                    break
                # 2026-10-22: 先看"是否已有答案正文、只是没落盘" —— 有就别判死。
                # 第一枪注入一次强指令让模型把正文写进文件；第二次仍未落盘才收下文本
                # (exit_reason=completed_with_answer)，绝不退回 idle_round_limit 把
                # 已经写好的 3.6k 字结论扔掉。
                _decl_action, _declared_txt = _declared_answer_stall_action(ctx)
                if _decl_action == "nudge":
                    ctx.forced_instructions = _declared_answer_write_nudge(
                        _declared_txt
                    )
                    logger.warning(
                        f"Stall guard: 已声明完成且有 {len(_declared_txt)} 字答案正文, "
                        f"但零交付物 → 注入强制 write_file 指令 (1/1)"
                    )
                    continue
                if _decl_action == "accept":
                    ctx.final_answer = _declared_txt
                    ctx.interrupted = True
                    ctx.exit_reason = "completed_with_answer"
                    _why_txt = (
                        "该 agent 类型禁用 write_file"
                        if _agent_cannot_write(ctx)
                        else "强推 write_file 后仍未落盘"
                    )
                    logger.warning(
                        f"Stall guard: {_why_txt} → 收下文本答案 "
                        f"({len(_declared_txt)} 字), exit_reason=completed_with_answer"
                    )
                    # 2026-11-09（四轮）: 质检门开时必须先审再收尾。
                    # 旧实现直接 break → 轮末质检块根本没跑到，stall 收下的正文
                    # （只读 explore 子代理最常见）成了绕过验收的侧门。
                    # 注意不能靠"落到下方质检块"——这条分支在 `if _guard_hit:` 内，
                    # 掉出去会继续执行 idle_round_limit 收尾，把 exit_reason 覆盖掉。
                    _audit = await _audit_answer_quality()
                    if _audit == "fail":
                        continue
                    _ledger_log_final_answer()
                    break
                _stall_br = (
                    f"连续 {_round_gap} 轮无步骤推进（{_stuck} 轮 stuck / {_idle_guard} 轮无工具调用，"
                    f"实质写入间隔 {_real_round_gap} 轮），交付物未写出。"
                )
                # 原地打转检测 (2026-11-10, 小雷考题 05 题 154 行 diff 反复改 solve_05.py 现场):
                # 若最近 N 轮都在**反复改同一个文件/执行同一条失败命令**, 把"卡点+根因猜测"
                # 显式写进断点, 下次续接先看根因而不是继续同一套改法。
                _stall_br += _detect_spin_point(ctx)
                ctx._blocked_reason = _stall_br
                # ponytail: 不设 final_answer — 留空让 post-loop 兜底链接管：
                # "搜索报告兜底"（有 fetch 数据无文件 → LLM 生成 HTML 落盘）会在收尾时
                # 用已有数据产出报告。真实测试：agent 写作瘫痪时系统接管产出，而非纯暂停。
                ctx.interrupted = True
                ctx.exit_reason = "idle_round_limit"
                # 2026-12-13: 显式标记"强制终止"来源，避免收尾兜底/澄清中间件
                # 把 final_answer 补成"需要您的确认"前缀后被外层误判 waiting_for_user。
                ctx.waiting_source = "forced_stop"
                _ledger_log_final_answer()
                logger.info(
                    f"Stall guard: round_gap={_round_gap} stuck={_stuck} idle={_idle_guard} → pause, "
                    f"断点已存: {getattr(ctx, '_blocked_reason', '')[:60]}"
                )
                break

        # ponytail: goal-round 续轮（deepseek-harness 原则1+2 的对齐实现）—
        # 上一轮是文本回复（无工具调用 = 完成的轮次）：
        #   目标已达成 → 该文本就是最终回答；目标未达成 → 注入续轮指令（inspect durable state），
        #   不强制、不硬限工具，agent 保持主动权；到 cap 由 round_limit blocker 收尾。
        _reply_text = ""
        _is_pending_or_ask = False
        if getattr(ctx, "consecutive_idle_rounds", 0) > 0 and not getattr(
            ctx, "final_answer", None
        ):
            _reply_text = getattr(ctx, "_pending_reply", "") or ""
            _is_pending_or_ask = False
            if _reply_text.startswith("{"):
                _x = _extract_text_from_json(_reply_text)
                if _x and not _is_raw_json_chunk(_x):
                    _reply_text = _x
                else:
                    _reply_text = ""
                _is_pending_or_ask = bool(_PENDING_INTENT_RE.search(_reply_text[:200]))
            _task = _classification_task(ctx)
            # P2⑦: 群聊唤醒豁免零交付物门（脚手架已声明「正文即交付物」），
            # 关键词命中判定走 _p03_production_flag（普通任务语义不变）
            _is_production = _p03_production_flag(ctx)
            _tp = getattr(ctx, "task_progress", None)
            _deliverable_ok = getattr(
                ctx, "_deliverable_verified", False
            ) or _has_real_deliverable(ctx)
            # 刀 3 (2026-10-11, 对齐 OpenCode "文字答案=完成"): 产出型任务无写文件,
            # 但 final_answer 是"实质文字答案"(≥150 字 + 非中间态) 且 LLM 主动声称完成
            # (agent_declared_complete) → 也算完成, 不逼写文件。
            # 关键门控: 仅 LLM 声明完成时实质答案才放行; 探查型无进展 (无 complete 声明,
            # 反复 find/ls/read 不产出) 仍走续轮逼推进, 防"探查够了就给段文字糊弄收工"
            # (10-11 实跑 agents 目录分析空转链)。
            # 2026-10-22 补充: 只读 agent（explore/analyze）写不了文件 → "交付物缺失"
            # 这道门它永远满足不了; 继续逼续轮只会让它重读同一批文件 (mini6 第二版就是
            # 这么被 Layer 6a 判 5 次相同调用硬杀的)。判据统一进 `_text_answer_acceptable`。
            _substantive_answer = _text_answer_acceptable(ctx, _reply_text)
            if _is_production and not _deliverable_ok and not _substantive_answer:
                # 目标未达成 → 续轮指令（goal-round 风格，durable state 为权威）
                _claimed = getattr(ctx, "_agent_claims_complete", False)
                _files = [
                    c.metadata.get("path")
                    for c in (_tp.completed_capabilities if _tp else [])
                    if c.kind == "file_written" and c.metadata.get("path")
                ]
                _ndata = len(_tp.completed_capabilities) if _tp else 0
                _next_step = (
                    next(
                        (s.description[:60] for s in ctx.plan if s.status == "pending"),
                        "",
                    )
                    if ctx.plan
                    else ""
                )
                _claim_note = (
                    "⚠️ 你刚声明所有 todos 已完成，但系统中没有交付物写入记录——"
                    "完成声明需要证据支持。\n"
                    if _claimed
                    else ""
                )
                _goal_round_text = (
                    f"<goal_round>\n"
                    f"Objective: {_task[:200]}\n"
                    f"Round: {ctx.react_depth + 1}/{ctx.max_iterations}\n\n"
                    f"Continue working toward the objective in this same session. Treat the current "
                    f"workspace, tool results, and durable session state as authoritative; inspect them "
                    f"instead of assuming earlier narration is still current. Current state:\n"
                    f"- 已写入文件: {', '.join(_files[:3]) or '无'}\n"
                    f"- 已收集数据: {_ndata} 项\n"
                    f"- 交付物尚未完成写入。\n"
                    + (f"- 当前步骤: {_next_step}\n" if _next_step else "")
                    + _claim_note
                    + f"Make concrete progress and verify the result: {_deliverable_chase_line(ctx)}\n"
                    f'无法继续时调用 update_goal(action="blocked", reason=具体原因)。\n'
                    f"不要只输出文本结束。\n"
                    f"</goal_round>"
                )
                # ponytail: 对齐 deepseek-harness — 续轮以 user 消息进入历史
                # （强信号："该你了"；system 注入是弱信号，模型会继续自说自话）
                ctx._conversation_history.append(
                    {
                        "role": "user",
                        "content": _goal_round_text,
                    }
                )
                ctx.forced_instructions = ""
                logger.info(
                    f"Goal-round continuation (user message): deliverable missing, round {ctx.react_depth + 1}/{ctx.max_iterations}"
                )
            else:
                # 目标已达成 或 非产出型任务 → 文本即最终回答（no tool calls = completed）
                # ponytail: 进行时意图文本（"现在我验证..."）是宣布下一步，不当最终回答 —
                #          询问/提议型文本（"是否需要我现在生成..."）也不当最终回答 —
                #          转为续轮信号（deepseek Ralph：complete 需 evidence，进行中文本无效）
                _is_pending_or_ask = bool(_PENDING_INTENT_RE.search(_reply_text[:200]))
        if _reply_text and _reply_text.strip() and not _is_pending_or_ask:
            if (
                _is_production
                and not _deliverable_ok
                and not _text_answer_acceptable(ctx, _reply_text)
            ):
                # 无交付物 → 注入续轮指令，不设为 final_answer
                _claim_note = (
                    getattr(ctx, "_agent_claims_complete", False)
                    and "\n⚠️ 你声明任务已完成，但系统中没有检测到交付物写入记录。"
                    or ""
                )
                _plan_step_hint = _goal_round_plan_hint(ctx)
                _goal_round_text = (
                    f"<goal_round>\n"
                    f"Objective: {_task[:200]}\n"
                    f"Round: {ctx.react_depth + 1}/{ctx.max_iterations}\n\n"
                    f"你刚声称任务完成，但无交付物证据。{_deliverable_chase_line(ctx)}\n"
                    f"- 已写入文件: {', '.join(getattr(ctx, '_written_files', []) or ['无'])}\n"
                    f"- 当前步骤: {_plan_step_hint}\n\n"
                    f'无法继续时调用 update_goal(action="blocked", reason=具体原因)。\n'
                    f"不要只输出文本结束。</goal_round>"
                )
                ctx._conversation_history.append(
                    {"role": "user", "content": _goal_round_text}
                )
                ctx.forced_instructions = ""
                logger.info(
                    f"P0-3 guard: production task without deliverable, forcing continuation, round {ctx.react_depth + 1}"
                )
            else:
                # 非产出型任务或已有交付物 → 正常设为 final_answer
                # P0-done化: 纯确认词 (done/ok/完成) 不当最终答案, 交兜底链
                if _TRIVIAL_CONFIRM_RE.fullmatch(_reply_text.strip()):
                    logger.info(
                        f"短完成标记拒收: {_reply_text.strip()[:40]!r} → 不当 final_answer, 交收尾兜底链"
                    )
                    ctx.final_answer = ""
                    ctx.interrupted = False
                elif _is_interim_statement(_reply_text.strip()):
                    logger.info(f"中间态声明拦截: {_reply_text[:60]!r} → 注入续轮指令")
                    ctx.forced_instructions = (
                        "你的回复是中间态声明（'Let me check...' / '现在我...'），不是结论。"
                        "请基于已有工具结果直接给出最终答案（结论+证据），"
                        "不要再宣布下一步。"
                    )
                elif getattr(ctx, "_data_ref_blocked", False):
                    # 门拒收态下纯文本"解释"不当最终答案 — 否则 final_answer 置位后
                    # 轮末 gate 拒收被洗白成 completed_with_answer (2026-10-07 gate_cli3/4 暴露)
                    ctx.final_answer = ""
                    ctx.interrupted = False
                    logger.info(
                        f"数据门拒收态: 纯文本回复不当最终答案, 维持拒收循环 "
                        f"(forced_instructions: {str(ctx.forced_instructions or '')[:60]!r})"
                    )
                elif gate_text := _gate_verification_claim(ctx, _reply_text):
                    # 2026-10-21 真机事故: 答复说"已写入并验证通过", 但会话从未
                    # read_file/运行过交付物 — 口头验证不收, 催一次真验证
                    # (verify_claim 单源; ≤3 次后放行, 用尽由完成门挂弹窗/判死)。
                    ctx.forced_instructions = gate_text
                    ctx.final_answer = ""
                    ctx.interrupted = False
                    logger.info(
                        f"验证声称门拒收: {_reply_text[:60]!r} → 催真验证 "
                        f"({gate_text[:80]!r})"
                    )
                else:
                    # 2026-10-21: `/Users/…` 式脑补路径纠偏 (有会话 ground truth 才改)
                    ctx.final_answer = _fix_hallucinated_paths(_reply_text.strip(), ctx)
                    _ledger_log_final_answer()  # 账本: 最终回答落档 (去重)
                    # 2026-11-09: 纯文本收尾在 L7005 才设 final_answer，而轮末验证证据门
                    # （L6706 `_postcondition_gate` 第一站）在此之前已早退（那时 final_answer
                    # 还是空、门直接 return）。于是带**红验证器**的会话走纯文本收尾时：
                    # 质检门（下方 L7033 `_audit_answer_quality`）先烧一次 LLM，再靠收尾
                    # 兜底（L7716）把 exit_reason 压回 verification_failed —— 两个门对同一
                    # 交付物抢判，口径不一致（验证器红的场景白白烧一次质检 LLM，归因也被
                    # 质检门抢先）。现在在正文设进去的当下重问验证门：红验证器 → 验证门
                    # 抢先（nudge→continue 让 LLM 重跑 / 预算耗尽→break），质检 LLM 零调用。
                    _v_block, _v_reason = _verification_evidence_gate(ctx)
                    if _v_block:
                        if getattr(ctx, "interrupted", False):
                            break  # 判死路径 (子代理 / 续接通道已用过), exit_reason 已置 verification_*
                        if getattr(ctx, "_verification_blocked", False):
                            # 2026-11-11: 弹窗态 (主代理首次用尽) — 不 continue (不再烧
                            #  LLM 重跑), 走下方轮末正常收尾链; 收尾期各门 (中间退出 /
                            # 软收尾提升 / 质检) 都认 _verification_blocked, 保持
                            # verification_* 归因 + 弹窗数据随 metadata 透传 CLI。
                            _ledger_log_final_answer()
                            break
                        else:
                            continue  # 注入纠正指令，下一轮 LLM 重跑验证器
                    # 2026-11-12 P1-A: 契约门同位重问 (与验证门同口径) —— 正文设进去
                    # 的当下契约未满足 (必需文件没写 / 测试没跑) → 门内 nudge/弹窗,
                    # 不等到收尾咽喉才独立再算 (早退出出口漏挂弹窗的根因同验证门 11-09 轮末顺序 bug)。
                    # 红线: 验证门 issue 在场时不重问契约门 —— 两门对同一交付物不许抢判
                    # (口径一致性: 验证器红是归因, 契约 nudge 会把 verification_* 洗成
                    # completion_contract_unmet, 与 11-09「验证门优先」红线冲突)。
                    _issue_v = None
                    try:
                        from core.multi_agent_v2.agents.verify_claim import (
                            verification_issue as _vi_check,
                        )

                        _issue_v = _vi_check(ctx, "")
                    except Exception:
                        _issue_v = None
                    if not _issue_v:
                        _c_block, _c_reason = _completion_contract_gate(ctx)
                        if _c_block:
                            if getattr(ctx, "interrupted", False):
                                break  # 判死路径 (子代理 / 续接通道已用过), exit_reason 已置 completion_contract_unmet
                            if getattr(ctx, "_verification_blocked", False):
                                # 弹窗态 (契约或验证门) — 走下方轮末正常收尾链, 保持归因不被洗白
                                _ledger_log_final_answer()
                                break
                            else:
                                continue  # 注入纠正指令，下一轮 LLM 补齐契约
                    # 质检门关（测试模式 / 显式关闭）→ 保持老行为：立刻收尾。
                    # 开 → 交给下方轮末 `_exiting_with_answer` 块先审正文质量。
                    if not _quality_gate_enabled():
                        ctx.interrupted = True
                        ctx.exit_reason = "completed_with_answer"
                        break
                # 进行时文本 → 注入指令要求 agent 用 update_goal 声明状态或输出完成总结
                if not ctx.forced_instructions:
                    ctx.forced_instructions = (
                        "⚠️ 你的回复是'宣布下一步'（如'现在我验证...'）而非任务完成。"
                        "请立即执行你宣布的动作（工具调用），"
                        '完成后调用 update_goal(action="complete") 或输出不含进行时意图的最终总结。'
                    )

        # ponytail: AI 质检 — 有 final_answer 且即将退出时，先审查质量。
        # 2026-11-09 真实场景实测（demo6）: 旧条件 `react_depth >= 3` 让质检门在
        # 「前 3 轮收敛」的任务里整个不触发（3 个场景质检调用次数均为 0，
        # 空壳/跑题正文照样 completed_with_answer 假完成）。质检审查的是
        # "即将退出的最终正文质量"，与任务复杂度/轮数无关，去掉 >= 3 门槛
        # —— 只要带正文退出就审，与「任务↔事实」绑定同源：不许正文质量
        # 没被验证就交差。`_quality_checked` 表示**本轮已审且通过**（防重复审）；
        # 开关见 `_quality_gate_enabled()`（测试模式默认关）。
        #
        # 2026-11-09 四轮：判定体抽成 `_audit_answer_quality()`（见函数定义），
        # 因为 stall guard 的 accept 分支原先自己 break，把这段整个绕过
        # （只读 explore 子代理的正文就是这样溜出去的）。两条收尾路径共用一份逻辑。
        _audit = await _audit_answer_quality()
        if _audit == "pass":
            break
        if _audit == "fail":
            continue
        # "off" → 质检门未启用，按原逻辑往下走

        # ponytail: 多轮无进展且有实质内容 → 中间退出，不浪费轮次
        # 2026-11-11: 验证门弹窗态 (_verification_blocked) 不走本提前退出 —
        # exit_reason 必须保留 verification_* (弹窗数据随 metadata 透传 CLI,
        # 否则 success 裁决 / answer_card 会把「验证未过」洗成正常完成)。
        # 弹窗态走「轮末正常收尾」: 保持 exit_reason 不置 interrupted,
        # 让正常收尾链走完 (软收尾提升/收尾兜底各有一道 _verification_blocked 门)。
        if (
            ctx.react_depth >= 3
            and getattr(ctx, "final_answer", None)
            and not _is_waiting_state(ctx)
        ):
            if getattr(ctx, "_verification_blocked", False):
                # 2026-11-11: 弹窗态 — 不置 interrupted/exit_reason (保持
                # verification_*), 直接退出轮循环走收尾链; 收尾兜底会再压一次归因。
                # 不 break 的话下面 plan/交付物分支还可能把归因改写成
                # no_progress_8_rounds / deliverable_complete (虽然兜底能压回,
                # 但没必要多绕一圈, 也不该在"验证未过"时宣称交付完成)。
                _ledger_log_final_answer()
                break
            else:
                if _check_postcondition_exit_guard(ctx):
                    continue
                ctx.interrupted = True
                ctx.exit_reason = "completed_with_answer"
                _ledger_log_final_answer()  # 账本: 最终回答落档 (去重)
                break

        if ctx.react_depth >= 3 and ctx.plan:
            done_count = sum(1 for s in ctx.plan if s.status == "done")
            if done_count == 0 and ctx.react_depth >= 8:
                print(
                    f"{prefix}    \033[31m◇ No progress after {ctx.react_depth} rounds\033[0m"
                )
                ctx.interrupted = True
                ctx.exit_reason = "no_progress_8_rounds"
                break

        if ctx.react_depth == ctx.max_iterations - 1:
            print(f"{prefix}    \033[33m◇ Final round\033[0m")

        # ponytail: 交付物观察/验证 — 写完交付物后不能立即结束，必须先 observe 验证
        # 解决"agent 写完文件就跳过验证"的问题；observe 结果会回传 LLM 供自我修正
        if ctx.plan and not ctx.interrupted:
            _tp = getattr(ctx, "task_progress", None)
            _has_output = any(
                c.kind == "file_written"
                for c in (_tp.completed_capabilities if _tp else [])
            )
            _task = _classification_task(ctx)
            _is_production = any(kw in _task for kw in _PRODUCTION_KEYWORDS)
            # 2026-11-11: 同 L3174 —— 命中后追加否定语境精化 (字面行保留供接线守卫扫描)。
            if _is_production:
                _is_production = _production_hits_unnegated(_task)
            # ponytail: 本轮刚完成成功写入（qa_passed）→ 交付物即达成，直接收尾。
            # 实证：计划账目阻塞（_remaining_need_output）会让"已产出有效交付物"的
            # 任务继续空转——模型的写入行为本身就是完成声明（update_goal 语义）。
            _wrote_this_round = bool(
                _tp
                and any(
                    c.kind == "file_written" for c in _tp.new_capabilities_this_round
                )
            )
            _just_verified = (
                getattr(ctx, "_deliverable_verified", False) and _wrote_this_round
            )
            if _has_output and _is_production and _just_verified:
                _written_path = next(
                    (
                        c.metadata.get("path")
                        for c in (_tp.completed_capabilities if _tp else [])
                        if c.kind == "file_written" and c.metadata.get("path")
                    ),
                    "",
                )
                # 已验证 = 系统回读确认(_deliverable_verified) 或 agent 主动 read_file/运行
                if getattr(
                    ctx, "_deliverable_verified", False
                ) or _check_deliverable_verified(ctx, _written_path):
                    # 已验证 → 允许完成
                    if not getattr(ctx, "final_answer", None):
                        ctx.final_answer = (
                            f"✅ 任务已完成，产出已写入：{os.path.expanduser(_written_path)}"
                            if _written_path
                            else "✅ 任务已完成。"
                        )
                    print(
                        f"{prefix}    \033[32m◇ \033[0m\033[2mDeliverable verified, finalizing\033[0m"
                    )
                    ctx.interrupted = True
                    ctx.exit_reason = "deliverable_complete"
                    break
                else:
                    # 未验证 → 触发观察指令（不立即结束），并回传观察结果给 LLM
                    if _written_path:
                        ctx._deliverable_verify_attempts = (
                            getattr(ctx, "_deliverable_verify_attempts", 0) + 1
                        )
                        if ctx._deliverable_verify_attempts <= 3:
                            ctx.forced_instructions = (
                                f"⚠️ 你已写入交付物：{_written_path}。"
                                "请先观察/验证它，不要立即结束：\n"
                                f"1. 立即 read_file 读取 {_written_path}，检查内容是否完整正确\n"
                                "2. 若为可运行的程序/游戏，用 execute_python/execute_shell 运行它验证\n"
                                "3. 确认无误后输出最终结果；若发现 bug，用 edit_file 修复后再输出"
                            )

        hr_tool = await chain.on_tool_end(ctx)
        if hr_tool and hr_tool.jump_to == "end":
            # 循环检测 → 询问用户如何恢复
            if getattr(ctx, "needs_user_intervention", False) and sys.stdin.isatty():
                _tool_name = (
                    ctx.last_error.split("工具 ")[1].split(" 已调用")[0]
                    if "工具 " in ctx.last_error
                    else ""
                )
                _hard = (
                    int(ctx.last_error.split("阈值=")[1].split(")")[0])
                    if "阈值=" in ctx.last_error
                    else 8
                )
                print(f"\n  \033[1;33m⚠️  {ctx.last_error}\033[0m")
                print(f"  \033[2m如何处理？\033[0m")
                print(
                    f"  \033[1;37m[1]\033[0m 继续执行 — 本次提高 {_tool_name} 上限到 {_hard * 3}"
                )
                print(f"  \033[1;37m[2]\033[0m 跳过搜索，用已有数据直接生成报告")
                print(f"  \033[1;37m[3]\033[0m 中止任务")
                try:
                    _choice = input("  \033[1;36m›\033[0m ").strip()
                except (EOFError, KeyboardInterrupt):
                    _choice = "3"
                if _choice == "1":
                    ctx.interrupted = False
                    ctx.needs_user_intervention = False
                    ctx.last_error = ""
                    for _mw in ctx._chain._middlewares:
                        if (
                            hasattr(_mw, "TOOL_FREQ_LIMITS")
                            and _tool_name in _mw.TOOL_FREQ_LIMITS
                        ):
                            _mw.TOOL_FREQ_LIMITS[_tool_name]["hard"] = _hard * 3
                        if hasattr(_mw, "_tool_freq"):
                            _mw._tool_freq = {}
                    print(
                        f"  \033[32m✓\033[0m {_tool_name} 上限已提高到 {_hard * 3}，继续执行..."
                    )
                    ctx._consecutive_idle_rounds = 0
                    ctx._consecutive_empty_run_rounds = 0
                    ctx._conversation_history = (
                        ctx._conversation_history[:-1]
                        if ctx._conversation_history
                        else []
                    )
                    continue
                elif _choice == "2":
                    print(f"  \033[33m→\033[0m 跳过搜索阶段，用现有数据生成报告...")
                    ctx.needs_user_intervention = False
                    ctx.interrupted = False
                    ctx.last_error = ""
                    break
                else:
                    print(f"  \033[31m→\033[0m 任务已中止")
                    ctx.last_error = "用户中止"
                    ctx.exit_reason = "user_aborted"
                    break
                break
            ctx.interrupted = True
            ctx.exit_reason = "loop_detected"
            ctx.last_error = ctx.last_error or hr_tool.reason or "中间件终止(tool_end)"
            break
        if hr_tool and hr_tool.jump_to == "retry":
            ctx.warnings.append(f"[重试] {hr_tool.reason}。")
            if ctx.plan:
                for step in ctx.plan:
                    if step.status == "running":
                        step.status = "failed"
                        ctx._step_retries[step.index] = (
                            ctx._step_retries.get(step.index, 0) + 1
                        )
            continue

    # ── 搜索报告自动生成兜底 ──
    _save_history()
    # 账本: 任务收口 — C11 (2026-11-18): user 条目已在**任务开头发** (M8 缝,
    # 带 ctx._user_entry_ledgered 标志); 收口只在 flag 缺失时兜底补发 (旧数据路径/
    # 异常路径没走到开头发)。最终回答改走 _ledger_log_final_answer (ctx 级内容
    # 去重 + "内容变化才落") — 旧直写 append_entry 绕过去重, 与轮末多个收尾出口
    # 连写, 10:32 会话实测同一段 final_answer 落 3 条。
    try:
        from core.memory.conversation_ledger import append_entry as _lg_append

        _uid_lg = str(getattr(ctx, "user_id", "") or "") or "default_user"
        if not getattr(ctx, "_user_entry_ledgered", False):
            # 修复(记账真相): 账本记用户原始输入——goal 续跑会改写 task_description
            raw_input = str(getattr(ctx, "_raw_user_input", "") or task_description)
            # C1: JSONL 单一真相源——user 原话全量（full=True 不再 2000 截断）
            _lg_append(
                _uid_lg, _sid, "user", raw_input, task=raw_input[:200], full=True
            )
            ctx._user_entry_ledgered = True
        _ledger_log_final_answer()
    except Exception:
        pass
    # ponytail: blocker 语义 — 轮次耗尽时收尾必须可诊断（对齐 goal-round-driver 的 round-limit）
    # 2026-11-18 方案 A: 续轮仍活着时不打 round_limit(失败类) — 配合主循环 L6985
    # 的守卫, 正常路径不会走到这里; 这里是兜底 (e.g. 外部把 interrupted 复位)。
    _round_limit_hit = (
        not ctx.interrupted
        and ctx.react_depth >= ctx.max_iterations
        and not _goal_round_active(ctx)
        and not getattr(ctx, "exit_reason", "")
    )
    if _round_limit_hit:
        ctx.exit_reason = "round_limit"
        _done_steps = sum(1 for s in ctx.plan if s.status == "done") if ctx.plan else 0
        _total_steps = len(ctx.plan) if ctx.plan else 0
        _last_pending = (
            next((s.description[:50] for s in ctx.plan if s.status == "pending"), "")
            if ctx.plan
            else ""
        )
        ctx.warnings.append(
            f"[round-limit] 已达轮次上限（{ctx.max_iterations}轮）。"
            f"进度：{_done_steps}/{_total_steps} 步。"
            f"未完成：{_last_pending or '最终收尾'}。"
        )
    if not ctx.final_answer:
        _has_search_data = any(
            r.get("tool_call", {}).get("name")
            in ("web_search", "fetch_url", "fetch_json")
            and r.get("success")
            for r in ctx.tool_results
        )
        _has_report_file = any(
            r.get("tool_call", {}).get("name") == "write_file" and r.get("success")
            for r in ctx.tool_results
        )
        # T8-2: 已存在的报告若"不完整"(有未填充 SECTION) 同样视为无可用产出 → 回退就地补齐
        # 事故 2026-09-20: 空壳报告存在导致回退分支被跳过, 追问场景无人修复原文件
        from core.multi_agent_v2.tools.report_check import find_incomplete_report

        _incomplete_report = (
            find_incomplete_report(ctx.tool_results) if _has_report_file else None
        )
        if _has_search_data and (not _has_report_file or _incomplete_report):
            from core.multi_agent_v2.tools.tool_result import (
                from_handler as _fmt_search,
            )

            # ponytail: agent 已把完整 HTML 报告当文本输出 → 直接落盘，不重新生成
            _agent_html = (getattr(ctx, "_pending_reply", "") or "").lstrip()
            if _agent_html.startswith("{"):
                _extracted = _extract_text_from_json(_agent_html)
                if _extracted and not _is_raw_json_chunk(_extracted):
                    _agent_html = _extracted.lstrip()
                else:
                    _agent_html = ""
            if _agent_html.startswith(("<!DOCTYPE", "<!doctype", "<html")):
                # 剥离可能的 markdown 代码栏
                if "```html" in _agent_html:
                    _agent_html = _agent_html.split("```html")[1].split("```")[0]
                elif "```" in _agent_html:
                    _agent_html = _agent_html.split("```")[1].split("```")[0]
                if len(_agent_html) > 1000 and ("</html>" in _agent_html.lower()):
                    from core.multi_agent_v2.tools.tool_registry import (
                        get_tool_registry,
                    )

                    _reg = get_tool_registry()
                    _wf_handler = _reg.get_handler("write_file")
                    if _wf_handler:
                        # T8-3: 目标路径 = 既有不完整报告 (就地修复), 否则任务显式路径/固定名;
                        # 禁止取用户原文做文件名 (事故: 产出 _Users_..._html_这.html 垃圾文件)
                        from core.multi_agent_v2.tools.report_check import (
                            resolve_report_target_path,
                        )

                        _report_path = _incomplete_report or resolve_report_target_path(
                            ctx.task_description or ""
                        )
                        await _wf_handler(
                            {"path": _report_path, "content": _agent_html}
                        )
                        print(
                            f"{prefix}    \033[32m◇ \033[0m\033[2mSaved agent output: \033[0m{_report_path}"
                        )
                        ctx.final_answer = f"✅ 分析报告已生成: {_report_path}"

            _search_outputs = []
            for tr in ctx.tool_results:
                tc = tr.get("tool_call", {})
                name = tc.get("name", "?")
                if name in ("web_search", "fetch_url", "fetch_json") and tr.get(
                    "success"
                ):
                    raw = tr.get("result", "")
                    txt = _fmt_search(raw)
                    if txt and txt != "None" and txt != "(无输出)":
                        _search_outputs.append(f"[{name}] {txt[:3000]}")
            if _search_outputs:
                print(
                    f"{prefix}    \033[1;37m◇ \033[0m\033[2mGenerating report...\033[0m"
                )
                _report_prompt = (
                    "基于以下搜索结果数据，生成一份完整的中文 HTML 分析报告。\n\n"
                    "要求：\n"
                    "- 完整的 <!DOCTYPE html> 格式，内嵌 CSS 样式\n"
                    "- 包含标题、发布日期、数据分类、趋势分析、总结\n"
                    "- 样式美观，背景用渐变色，字体优雅\n"
                    "- 所有内容用中文，数据逐条列出（禁止省略或截断）\n"
                    "- 保持精炼：总长度控制在 6KB 以内，避免冗余装饰\n"
                    f"数据：\n{chr(10).join(_search_outputs[:3])}\n\n"
                    "直接输出完整的 HTML 代码，不要输出其他内容。"
                )
                try:
                    from core.engine.llm_backend import get_llm_router

                    _router = get_llm_router()
                    if _router and _router.is_available():
                        from core.ui.spinner import shimmer_spinner

                        async with shimmer_spinner("Generating report…"):
                            _html_resp = await asyncio.wait_for(
                                _router.chat(
                                    [{"role": "user", "content": _report_prompt}],
                                    temperature=0.3,
                                    max_tokens=8000,
                                ),
                                timeout=90,
                            )
                        _html_text = str(_html_resp) if _html_resp else ""
                        if "```html" in _html_text:
                            _html_text = _html_text.split("```html")[1].split("```")[0]
                        elif "```" in _html_text:
                            _html_text = _html_text.split("```")[1].split("```")[0]
                        if "<!DOCTYPE html>" in _html_text or "<html" in _html_text:
                            from core.multi_agent_v2.tools.tool_registry import (
                                get_tool_registry,
                            )

                            _reg = get_tool_registry()
                            _wf_handler = _reg.get_handler("write_file")
                            if _wf_handler:
                                # T8-3: 同上一分支 — 就地修复 / 显式路径 / 固定名, 三选一
                                from core.multi_agent_v2.tools.report_check import (
                                    resolve_report_target_path,
                                )

                                _report_path = (
                                    _incomplete_report
                                    or resolve_report_target_path(
                                        ctx.task_description or ""
                                    )
                                )
                                await _wf_handler(
                                    {"path": _report_path, "content": _html_text}
                                )
                                print(
                                    f"{prefix}    \033[32m◇ \033[0m\033[2mReport: \033[0m{_report_path}"
                                )
                                ctx.final_answer = f"✅ 分析报告已生成: {_report_path}"
                            else:
                                ctx.final_answer = _html_text
                        elif _html_text:
                            ctx.final_answer = _html_text
                except Exception as _e:
                    logger.debug(f"自动生成报告失败: {_e}")

    # 2026-09-20 审计: final_answer 定稿净化 — 提示词要求 LLM "工具调用前先输出 <thinking> 推理",
    # 中断路径 (middleware kill / 轮次耗尽) 时思考碎片 + 中间态文本 (实测: "I'll continue the
    # analysis..." / "<thinking>...我先获取...") 原样泄漏成最终答案与交付物。单一净化点:
    if ctx.final_answer:
        _san = strip_thinking_blocks(ctx.final_answer)
        if _san:
            ctx.final_answer = _san
        else:
            ctx.final_answer = ""  # 纯思考块 → 视为无答案, 交给下方兜底链

    # 兜底：无 final_answer 时从最近回复提取（不限 tool_results 有无）
    if not ctx.final_answer:
        _last_reply = getattr(ctx, "_pending_reply", "") or ""
        if _last_reply.startswith("{"):
            extracted = _extract_text_from_json(_last_reply)
            if extracted and not _is_raw_json_chunk(extracted):
                _last_reply = extracted
        _last_reply = strip_thinking_blocks(_last_reply)
        # ponytail: 进行时意图文本（"现在我验证..."）不是完成声明，不入 final_answer
        # P0-1: 原始 JSON chunk（content 空 + 悬空 tool_call）与提取失败哨兵一律拒收
        # 2026-09-20: _PENDING_INTENT_RE 漏掉 "I'll" / "我先" 开头 (双事故实证), 补 _is_interim_statement 双保险
        # 2026-10-28: **短答案不许因为长度被丢**。旧条件 `len > 20` 把 "好" / "2" / "是"
        # 这类真答案当噪声扔掉 → final_answer 空 → 子代理被判"未返回有效结果", 用户屏幕
        # 上一个字都没有 (真机 /task "只回答一个字：好", session c9dc6dda4496 seq2 = "好")。
        # 只对**非产出型**任务放开长度门: 产出型仍要 ≥20 字, 免得把 "好的, 我来"
        # 这类填充话当成交付正文。
        _short_answer_ok = len(_last_reply) > 20 or not _is_production_task_sync(ctx)
        if (
            _last_reply
            and _short_answer_ok
            and not _PENDING_INTENT_RE.search(_last_reply[:200])
            and not _is_interim_statement(_last_reply)
        ):
            _g = _final_answer_guard(_last_reply)
            if _g:
                ctx.final_answer = _g

    # 兜底：有工具结果但无 final_answer 时让 LLM 总结
    if not ctx.final_answer and ctx.tool_results:
        from core.multi_agent_v2.tools.tool_result import from_handler as _fmt_result

        outputs = []
        for tr in ctx.tool_results:
            tc = tr.get("tool_call", {})
            name = tc.get("name", "?")
            # 控制面工具回执不是答复素材 — 喂给总结器只会让它把"完成声明已记录"
            # 当结论 (2026-10-27 真机 df20ffb3)。
            if name in _CONTROL_PLANE_TOOLS:
                continue
            ok = tr.get("success", False)
            raw = tr.get("result", "")
            txt = _fmt_result(raw)
            if ok and txt and txt != "None" and txt != "(无输出)":
                # ponytail: 优先保留 task/orchestrate 的子代理结果，其次按顺序
                _excerpt = txt[:2000] if name in ("task", "orchestrate") else txt[:500]
                outputs.append(f"[{name}] {_excerpt}")
        if outputs:
            # ponytail: 子代理结果优先，其余按时间顺序，最多 8 条
            _subagent = [
                o
                for o in outputs
                if o.startswith("[task]") or o.startswith("[orchestrate]")
            ]
            _others = [o for o in outputs if o not in _subagent]
            _selected = (_subagent + _others)[:8]
            summary = "\n\n".join(_selected)
            from core.engine.llm_backend import get_llm_router

            router = get_llm_router()
            # P1-3C: 单后端 fail-fast — 若 LLM 后端不可用/连续失败，总结调用用 15s 短超时
            # 一次即弃，直接落到 tool_results 兜底，不空转 3 次退避（~150s+）。
            # 逻辑抽成 _summary_timeout_for(router) 以便单独回归测试（2026-09-17 实测闭环）。
            _sum_timeout = _summary_timeout_for(router)
            # 2026-10-08 修复 (Bug C): 被强制中断/轮次耗尽后的兜底总结, 若仍要求
            # "完整详细"会诱导 LLM 把半截数据硬写成完整分析 (2026-10 日志踩过)。
            # 按 exit_reason 区分中断类 vs 正常完成类, 中断类换成"不完整/别伪装"文案。
            _INTERRUPTED_EXIT_REASONS = (
                "middleware_kill",
                "idle_round_limit",
                "llm_timeout",
                "subagent_idle_timeout",
                "data_reference_missing",
            )
            _exit_reason = getattr(ctx, "exit_reason", "") or ""
            _is_interrupted = any(
                _exit_reason.startswith(r) or _exit_reason == r
                for r in _INTERRUPTED_EXIT_REASONS
            )
            if _is_interrupted:
                _sum_system_prompt = (
                    "基于工具执行结果给出总结。注意：本次任务被中途终止/轮次耗尽，结果可能不完整。"
                    "请如实说明哪些结论基于已抓到的工具结果、哪些是未验证的推断，"
                    "不要伪装成已完成的完整分析；明确指出还缺哪些信息。用中文，直接输出结果，不要输出JSON。"
                )
            else:
                # 2026-11-13 现场 1ce9fc61: 旧文案「用完整详细的中文…覆盖项目概况、
                # 技术栈、目录结构、关键发现」是给**分析项目**类任务套的报告模板, 却当
                # **所有**任务的兜底 → 做题/写代码类任务收尾被写成「项目分析报告」腔,
                # 不回答「哪道过了 / 还缺什么 / 下一步」, 摘要器还基于截断流水硬套模板
                # 写出与工具账本矛盾的事实 (例「环境缺 shell 能力」而实际 60 次 shell
                # 全成功)。改为**任务导向**, 口径对齐 base.txt "Final answer discipline"
                # (结果先行)。分析报告模板只在用户明确要报告时才许套。
                _failure_hint = ""
                if _exit_reason:
                    _failure_hint = (
                        f"\n\n终止原因: {_exit_reason}。按以下给出下一步建议："
                        f"middleware_kill→换工具或调整参数；idle_round_limit→先交付部分结果再续接；"
                        f"llm_timeout→拆段执行或增大 timeout；subagent_idle_timeout→检查子代理是否卡在同一工具，重发时加大工具 timeout；"
                        f"data_reference_missing→先 re-read 关键文件或 re-fetch 数据；verification_*→根据验证器输出定位并修复失败文件。"
                        f"若原因不明，给出≥2 条可执行的下一步（换什么工具/什么参数/什么路径，不可只说‘换个方法’）。"
                    )
                _sum_system_prompt = (
                    "基于工具执行结果，直接回答用户的原始任务（结果先行，用中文）："
                    "① 已做完什么；② 失败在哪个步骤/工具（引用工具名和错误片段）；"
                    "③ 已尝试过哪些方法（每条标注成功/失败）；④ ≥2 条可执行的下一步建议（换什么工具/参数/路径，不可只说‘换个方法’）。"
                    "交付物/结果在哪个路径（引用真实路径，别复述过程）。"
                    "验证过什么（引用关键输出/通过数）；未跑过/未验证的内容必须如实标注「未验证」，不许写成已完成。"
                    "除非用户明确要一份报告，否则不要套「项目概况/技术栈/目录结构」"
                    "这类分析报告模板。直接输出结果，不要输出JSON。"
                    f"{_failure_hint}"
                )
            try:
                from core.ui.spinner import shimmer_spinner

                async with shimmer_spinner("Summarizing…"):
                    final_resp = await asyncio.wait_for(
                        router.chat(
                            [
                                {"role": "system", "content": _sum_system_prompt},
                                {
                                    "role": "user",
                                    "content": f"原始任务: {_task_safe[:500]}\n\n工具执行结果:\n{summary}\n\n请给出最终总结。",
                                },
                            ],
                            temperature=0.3,
                            max_tokens=32768,
                        ),
                        timeout=_sum_timeout,
                    )
                text = str(final_resp) if final_resp else ""
                if text.startswith("{"):
                    extracted = _extract_text_from_json(text)
                    if extracted and not _is_raw_json_chunk(extracted):
                        text = extracted
                    else:
                        text = ""
                # ponytail: Summarizing 兜底也要防截断 — 真实测试：总结输出到尾段
                # "结----" 戛然而止。truncated 标记检测 + 一次续写重试
                _sum_truncated = (
                    getattr(final_resp, "truncated", False)
                    if hasattr(final_resp, "truncated")
                    else False
                )
                if _sum_truncated and len(text) > 200:
                    _half = text.rstrip()
                    _resume = await asyncio.wait_for(
                        router.chat(
                            [
                                {
                                    "role": "system",
                                    "content": "继续上一条总结，从断点续写剩余部分，不要重复已有内容。",
                                },
                                {
                                    "role": "user",
                                    "content": f"上一条总结已输出到：\n{_half[-500:]}\n\n请从断点处继续，输出剩余部分。",
                                },
                            ],
                            temperature=0.3,
                            max_tokens=32768,
                        ),
                        timeout=30,
                    )
                    _tail = str(_resume) if _resume else ""
                    if _tail and not _tail.startswith("{"):
                        text = text + "\n" + _tail
                # P0-1: 落 final_answer 前最后一道守卫 — 原始 JSON chunk/哨兵拒收
                _g = _final_answer_guard(text)
                if _g and _g != "None" and len(_g) > 20:
                    ctx.final_answer = _g
                    # 标记: 这是 harness 触发的总结, 不是 agent 自己的收尾答复
                    # → 不许被"软收尾提升为完成"当成任务做完 (P5)
                    ctx._final_answer_synthetic = True
            except Exception:
                pass
        # 兜底：纯文本提取最后的成功工具结果
        # （数据门拒收完成时不救 — 假完成不得溜回 ✅, ctx._data_ref_blocked 仍为 True 时跳过）
        # 2026-10-27: 跳过控制面工具 — update_goal 的回执("✅ 完成声明已记录")
        # 不是答复正文。真机 df20ffb3 就是被这条兜底当成了"回答"。
        if not ctx.final_answer and not getattr(ctx, "_data_ref_blocked", False):
            from core.multi_agent_v2.tools.tool_result import (
                from_handler as _fmt_result2,
            )

            for last in reversed(ctx.tool_results):
                _ln = str(((last.get("tool_call") or {}).get("name")) or "")
                if _ln in _CONTROL_PLANE_TOOLS:
                    continue
                if last.get("success"):
                    raw = last.get("result", "")
                    txt = _fmt_result2(raw)
                    if txt and txt != "None" and txt != "(无输出)":
                        ctx.final_answer = txt
                        ctx._final_answer_synthetic = True  # 工具输出≠模型结论
                        break

        # 2026-10-27 收尾兜底第三层：LLM 总结没产出 + 没有可用的单条工具结果
        # → 机械交代（零 LLM，只陈述执行痕迹）。保证"执行完一定有话可说",
        # 且明确标注这是机械记录而非模型结论。
        if not ctx.final_answer and not getattr(ctx, "_data_ref_blocked", False):
            _mech = _mechanical_answer_from_tool_results(ctx, _task_safe)
            if _mech:
                ctx.final_answer = _mech
                ctx._final_answer_synthetic = True  # 机械交代不是任务成功
                logger.warning(
                    "收尾无正文 → 机械交代兜底 (%d 字符, 工具 %d 次)",
                    len(_mech),
                    len(ctx.tool_results or []),
                )

    # 2026-09-20: 中断可见提示 — 中间件强杀必有 goals 快照, 告诉用户可续接 (对齐 hermes -c)
    # 数据门拒收时不得用该提示兜底 final_answer: 任何非空 final_answer 都会让
    # success=bool(final_answer) 变 True (假完成复活), 且盖掉 3262 行的
    # exit_reason=data_reference_missing 强制 — b1 守卫 (middleware_kill_plan
    # 与门拒收叠加的退出序) 靠此分支保持 success=False。
    if (
        str(getattr(ctx, "exit_reason", "")).startswith("middleware_kill")
        and not str(ctx.final_answer or "").startswith("需要您的确认")
        and not ctx._is_subagent
        and not getattr(ctx, "_data_ref_blocked", False)
    ):
        _hint = _MIDDLEWARE_KILL_HINT
        ctx.final_answer = (
            (str(ctx.final_answer).rstrip() + _hint)
            if ctx.final_answer
            else _hint.strip()
        )

    # 持久化对话记录到 session artifact
    if ctx._conversation_history and not ctx._is_subagent:
        try:
            from core.memory.session_manager import get_session_manager

            _sm = get_session_manager()
            _conv_text = "\n\n".join(
                f"[{m.get('role','?')}] {str(m.get('content',''))[:500]}"
                for m in ctx._conversation_history[-30:]  # 最近30轮
            )
            if _conv_text:
                _sm.record_artifact(
                    "conversation_log", f"# Conversation Log\n\n{_conv_text}"
                )
        except Exception:
            pass

        # P3 (2026-10-18 体检): 思考链落 artifacts/reasoning.md (仅主代理)。
        # ctx._reasoning_parts 由 LLM 调用后提取 (chat_stream_compat 序列化进
        # reply JSON 的 reasoning_content)。无 reasoning 时不落 (不脑补)。
        if not ctx._is_subagent and getattr(ctx, "_reasoning_parts", None):
            try:
                from core.memory.session_manager import get_session_manager

                _sm = get_session_manager()
                _reasoning_md = "# Reasoning (思考链)\n\n" + "\n\n---\n\n".join(
                    ctx._reasoning_parts
                )
                _sm.record_artifact("reasoning", _reasoning_md)
            except Exception:
                pass

    # ── 标准 session 状态机收尾: 记录完成 + 显示（可观测性③）──
    # 用户能从日志看到标准 SQLite session 的 turn 生命周期 (running→complete)
    try:
        _sid_f = getattr(ctx, "_session_id", None)
        _status_f = "complete" if ctx.final_answer else "interrupted"
        if _sid_f:
            from core.memory.session_db_standard import StandardSessionDB

            _std_db_f = StandardSessionDB()
            # 2026-10-27: 不再用 upsert(meta={...}) —— 那是整体覆盖, 会把
            # run_state 写进 meta 的 rounds/files/exit_reason 冲掉。
            _std_db_f.patch_meta(_sid_f, task=_task_safe[:500])
            _std_db_f.set_status(_sid_f, _status_f)
            print(f"    \033[36m◇ Session {_sid_f[:16]}... → {_status_f}\033[0m")
    except Exception as e:
        logger.debug(f"StandardSessionDB finalize skipped: {e}")

    # P0-prodgate: 产出型任务零交付完成门（收尾咽喉点，落盘 v2_result 前最后拦截）。
    # 根因: 无 plan 路径下，收尾 LLM 总结常以"是否需要我现在生成该文件？"问句收尾，
    # 把"要文件"任务在零交付时假完成（真实日志 session 138c032c: 要 汇总报告.html，
    # 模型只读文件就回问句并 complete，HTML 一个字节没写）。
    # 判定: 要文件(_pg_prod) 且 一个文件都没写(not _pg_deliv) 且 答案以问句收尾(_pg_q)
    # → 把 final_answer 降级为明确的"未生成"提示，不再把问句当成功交付。
    # 仅主代理触发；分析型纯文本结论（非问句收尾）不受影响。
    if not ctx._is_subagent:
        _pg_prod, _pg_deliv, _pg_q = _production_gate(ctx)
        if _pg_prod and not _pg_deliv and _pg_q:
            logger.warning(
                "P0-prodgate: 产出型任务零交付 + 问句收尾 → 拒收假完成. task=%r",
                (ctx.task_description or "")[:80],
            )
            ctx.final_answer = (
                "⚠️ 本次未能生成你要求的文件/报告：任务要求产出，但当前未写入任何文件，"
                "且上一回答以问句收尾（要不要我生成 类）。"
                "请明确回复「立即生成」，我会用 write_file 把交付物写入桌面。"
            )
            ctx.exit_reason = "production_gate_no_deliverable"

    # ponytail: final_answer 收尾处置（>=50字），仅主代理；子代理不污染
    # 2026-12-13: 默认 = 完整答复打进执行日志（不落桌面，每轮各占一段，
    # 用户回看日志即见每一步结果）；XIAOLEI_DESKTOP_RESULT=1 回滚旧
    # 「写 ~/Desktop/v2_result.txt」行为（P0-1.C 拒收防线两种模式都生效）。
    # 2026-11-02: 编排（workflow）节点同样不写桌面 — 一次编排 3 个节点各覆盖写
    # 一次 ~/Desktop/v2_result.txt（现场 3 次 "Saved result to"），还盖掉主会话
    # 上一次的结果。节点输出仍原样返回 JS 桥/下游节点，只是不落桌面。
    # 2026-11-03: 旧的内联落盘代码已改为调用 _save_final_answer_to_desktop()
    # 单一落盘点（P0-1.C 拒收防线保留，workflow 节点跳过）。
    if ctx.final_answer and len(ctx.final_answer) >= 50 and not ctx._is_subagent:
        _save_final_answer_to_desktop(ctx)

    # ponytail: 已有 final_answer 但 plan 还显示 pending → 兜底补齐。
    # BUT: file_written(path=...) steps must verify the file exists on disk.
    # 暂停类收尾（stall guard/agent blocked）不补齐 — 断点账目必须如实反映未完成状态
    _exit_pause = getattr(ctx, "exit_reason", "") in (
        "idle_round_limit",
        "agent_declared_blocked",
    )
    if ctx.final_answer and ctx.plan and not _exit_pause:
        for step in ctx.plan:
            if step.status != "pending":
                continue
            _can_advance = True
            for cond in step.postconditions:
                if cond.startswith("capability:file_written(path="):
                    _path = cond[len("capability:file_written(path=") :].rstrip(")")
                    if not os.path.exists(os.path.expanduser(_path)):
                        _can_advance = False
                        break
            if _can_advance:
                step.status = "done"

    # ponytail: on_finish 必须在兜底之后调用，确保 final_answer 非空时写入记忆
    await chain.on_finish(ctx)

    # 压测修复(2026-09-22): 顶层任务收尾清父代理全局状态 — 防跨任务子代理上下文污染
    try:
        if not getattr(ctx, "_is_subagent", False):
            from .subagent.spawn import clear_parent_state

            clear_parent_state()
    except Exception:
        pass

    # ponytail: round_limit → final_answer 附带 blocker 说明，可诊断而非静默
    if _round_limit_hit:
        _blocker = next((w for w in ctx.warnings if w.startswith("[round-limit]")), "")
        if _blocker and ctx.final_answer and _blocker not in ctx.final_answer:
            ctx.final_answer = f"{ctx.final_answer}\n\n{_blocker}"

    # ── goal / run_state 持久化已统一移到收尾最末（契约门之后）──
    # 2026-10-27: 旧实现把便利贴写在这里，而下面的完成契约门还能把
    # exit_reason 改成 completion_contract_unmet —— 快照会记成"已完成"。
    # 现在统一由 `_persist_run_state()` 在 `_exit` 定稿后写一次（见下方）。

    # ── 2026-10-23 收尾咽喉：任务契约 + 子代理结论抽查 ───────────────────
    # 循环内的 `_postcondition_gate` 会先拦截并给模型补齐机会；这里做最后一次
    # 如实裁决 —— 补不齐就 success=False，绝不把"没写必需文件 / 没跑测试 /
    # 没核实子代理结论"包装成完成。
    if not ctx._is_subagent:
        if getattr(ctx, "plan_only_mode", False):
            # 2026-11-27 规划模式白名单收尾: 不跑 evaluate_completion_contract
            # (契约物检查), 只按 plan_mode 门判定。计划文件缺失 → 非完成类归因
            # plan_not_written (可 -c 续接), todo 缺失仅打标记不判死 (口径从宽)。
            try:
                from core.multi_agent_v2.agents.plan_mode_gate import (
                    plan_mode_plan_written,
                    plan_mode_todos_created,
                )

                _plan_ok = plan_mode_plan_written(ctx)
                if not _plan_ok:
                    ctx.exit_reason = "plan_not_written"
                    ctx.last_error = "规划模式未写入 plans 目录的计划文件"
                    _p_note = "\n\n⚠️ 规划模式未落盘计划文件 (plans 目录), 标记为未完成, 可用 -c 续接"
                    if ctx.final_answer and _p_note.strip() not in ctx.final_answer:
                        ctx.final_answer = str(ctx.final_answer).rstrip() + _p_note
                    logger.warning("规划模式收尾: 计划文件缺失 → plan_not_written (可续接)")
                elif not plan_mode_todos_created(ctx):
                    # todo 缺失口径从宽: 仅标记留痕, 不判死不改归因 (用户「非必要必须」)。
                    ctx._plan_mode_todos_missing = True
                    logger.info("规划模式收尾: 计划已写但无 todo 清单 (仅标记, 不判死)")
            except Exception as _pm_e:
                logger.debug(f"规划模式收尾检查跳过: {_pm_e}")
        # 2026-11-27 规划模式白名单: 契约物检查 (evaluate_completion_contract) 整块跳过,
        # 规划模式收尾只走上方 plan_mode 判定。
        if not getattr(ctx, "plan_only_mode", False):
            try:
                _cv = evaluate_completion_contract(
                    str(ctx.task_description or ""),
                    ctx.tool_results,
                    can_write=not _agent_cannot_write(ctx),
                    node_task=_classification_task(ctx),
                )
                if not _cv.get("ok"):
                    _cv_detail = str(_cv.get("detail") or "任务契约未满足")
                    # 2026-11-12 P1-A: 先跑契约收尾兜底 (与验证门 `_finalize_verification_issue`
                    # 同位: 在 `_promote_soft_stop` 之前) —— 挂「继续补齐契约/收手」弹窗数据,
                    # 归因压回 completion_contract_unmet 不被洗白, 再走下方的原如实标注。
                    # 2026-12-20: 把 verdict 一起传 —— 收尾兜底弹窗挂进度核对块
                    # (缺项/已写文件/下一步), 用户不再盲选「继续/收手」。
                    _finalize_contract_issue(ctx, _cv_detail, _cv)
                    # 口径一致性: 验证门弹窗态在场时 (验证器证据不足 / unbacked claim 是主归因),
                    # 契约标注只留痕不改归因 —— 与 L8160「_verification_blocked 不许提升」
                    # 同款语义: verification_* 归因不许被契约门洗白 (E2E 暴露: 红验证器 +
                    # 契约同时未满足时, 契约标注先跑会把 verification_failed 改写成
                    # completion_contract_unmet, 验证门拦截的弹窗数据归因漂移)。
                    if not getattr(ctx, "_verification_blocked", False):
                        ctx.exit_reason = "completion_contract_unmet"
                        ctx.last_error = _cv_detail
                        _cv_note = f"\n\n⚠️ 完成契约未满足：{_cv_detail}"
                        if ctx.final_answer and _cv_note.strip() not in ctx.final_answer:
                            ctx.final_answer = str(ctx.final_answer).rstrip() + _cv_note
                        logger.warning(f"收尾契约未满足，success=False: {_cv_detail[:200]}")
            except Exception as _cv_e:
                logger.debug(f"收尾契约检查跳过: {_cv_e}")
        try:
            _v_need, _v_detail, _v_done, _v_need_n = _subagent_verification_status(ctx)
            if _v_need:
                ctx.exit_reason = "subagent_verification_missing"
                ctx.last_error = _v_detail
                _v_note = f"\n\n⚠️ 子代理结论未经充分核实：{_v_detail}"
                if ctx.final_answer and _v_note.strip() not in ctx.final_answer:
                    ctx.final_answer = str(ctx.final_answer).rstrip() + _v_note
                logger.warning(
                    f"收尾子代理结论抽查不足，success=False: {_v_detail[:200]}"
                )
        except Exception as _v_e:
            logger.debug(f"收尾子代理抽查检查跳过: {_v_e}")

    # P5 (2026-10-27): 有正文的软收尾提升为完成类 —— 必须在 persist 之前,
    # 否则落盘/快照会按 idle_round_limit 记成"未完成", 续接时又从头再来。
    #
    # 2026-11-09（四轮）: 提升 = 把正文扶正成"完成"，同样不许绕过质检。
    # 这是循环外最后一道侧门（stall guard 收下正文 → 循环按 idle_round_limit
    # 结束 → 这里又把同一段正文升成 completed_with_answer）。只审"确实要提升"
    # 的情形，已审过的正文（`_quality_checked`）不重复审。
    try:
        # 2026-11-11: 先跑验证兜底再提升 —— 顺序红线。红验证器预算用尽时
        # `idle_round_limit` 若先被 `_promote_soft_stop` 提升成
        # completed_with_answer，会①烧一次没意义的质检 LLM（口径一致性要求
        # qc==0）②把 verification_* 归因洗白，只剩后面兜底压回来。
        _finalize_verification_issue(ctx)
        _new_exit = _promote_soft_stop(
            getattr(ctx, "exit_reason", ""), ctx.final_answer, ctx
        )
        # 2026-11-12 P1-A: 契约弹窗态与验证门弹窗态同口径 —— 归因是「契约未满足」的
        # 如实陈述, 不许被提升洗白 (与上方 L8117 的 _verification_blocked 守卫同款,
        # 这里契约弹窗与验证弹窗共享同一个 _verification_blocked 标记)。
        if getattr(ctx, "_verification_blocked", False):
            _new_exit = getattr(ctx, "exit_reason", "")
        if (
            _new_exit != getattr(ctx, "exit_reason", "")
            and _new_exit == "completed_with_answer"
            and not getattr(ctx, "_verification_blocked", False)
            and _quality_gate_enabled()
            and getattr(ctx, "final_answer", None)
            and not getattr(ctx, "_quality_checked", False)
        ):
            _q_task_sp = (
                getattr(ctx, "_goal_anchor", "")
                or getattr(ctx, "task_description", "")
                or ""
            )
            _fb_sp = await _ai_quality_check(
                ctx.final_answer,
                task=_q_task_sp,
                evidence=_verification_evidence_for_prompt(ctx),
            )
            if _fb_sp:
                ctx.exit_reason = "quality_check_failed"
                ctx.last_error = f"质检未通过: {_fb_sp}"
                logger.warning(
                    "软收尾提升被质检拦下: %s + %d 字正文 → quality_check_failed (%s)",
                    getattr(ctx, "exit_reason", ""),
                    len(str(ctx.final_answer or "")),
                    str(_fb_sp)[:80],
                )
                _ledger_log(
                    "system",
                    f"交付验收未通过（软收尾提升前拦截）: {_fb_sp}",
                    tool="quality_gate",
                    tool_success=False,
                    tool_args=str(_q_task_sp)[:200],
                )
                _new_exit = ctx.exit_reason
            else:
                ctx._quality_checked = True
        if _new_exit != getattr(ctx, "exit_reason", ""):
            logger.warning(
                "软收尾提升为完成: %s + %d 字正文 → %s (模型没调 update_goal 但答案已给全)",
                getattr(ctx, "exit_reason", ""),
                len(str(ctx.final_answer or "")),
                _new_exit,
            )
            ctx._soft_stop_promoted_from = getattr(ctx, "exit_reason", "")
            ctx.exit_reason = _new_exit
    except Exception as _sp_e:
        logger.debug("软收尾提升跳过: %s", _sp_e)

    # 环境即记忆 (2026-10-27): 所有门禁裁决完、exit_reason 定稿后，统一落一次：
    #   会话 JSON + 运行痕迹(runs/<sid>) + 会话状态 + 未完成便利贴(兼容)。
    # 正常路径走到这里；取消/异常路径由外层 run_react 薄壳兜底调用同一函数。
    #
    # 2026-11-05 (批 4 修⑬): 落盘前先把提取失败哨兵从 final_answer 里剔掉 ——
    # 既有的 _final_answer_guard 只做全等判定，哨兵被拼接后就漏网，会原样写进
    # 会话 JSON / runs 快照 / answer_display（现场 chess_render）。
    try:
        ctx.final_answer = _strip_empty_reply_sentinel(ctx.final_answer)
    except Exception:
        pass

    # ── 验证证据门"预算用尽"硬失败兜底 (2026-11-09) ───────────────────
    # 判定体已抽成 `_finalize_verification_issue`（单一来源，2026-11-11）；
    # 这里再跑一次幂等兜底，兜住上方 strip 哨兵 / 落盘前又动过正文的路径。
    _finalize_verification_issue(ctx)

    _persist_run_state(ctx, task_description)
    # 注: `_exit` 必须在 persist 之后取 —— 它可能把 exit_reason 改写为
    # data_reference_missing（数据门拒收）。
    _exit = getattr(
        ctx,
        "exit_reason",
        "completed_with_answer" if ctx.final_answer else "no_progress_8_rounds",
    )

    # 2026-11-20: 执行流程快照（方案 B：无时间戳）—— 任务完成时把完整页面结构化
    # 存入账本作为 kind="execution_flow" 条目。C11 /switch 切换会话时直接渲染完整页面，
    # 无需从碎片工具条目重组。历史数据无 execution_flow 时回退原来的碎片重组渲染。
    try:
        _append_execution_flow_snapshot(ctx, task_description, _exit)
    except Exception:
        pass

    # 2026-10-26 答复成形: final_answer 原样保留 (多道门/测试以它为输入),
    # 额外产出给人看的答复 (answer_display) + 结构化事实 (answer_card)。
    # 只在收尾后做, 不改任何门禁语义; 失败静默回退原答复。
    _answer_card = None
    _answer_display = ""
    try:
        from .answer_card import finalize_answer

        _answer_card = finalize_answer(ctx, _exit)
        if _answer_card is not None:
            _answer_display = _answer_card.text
    except Exception as _ac_e:
        logger.debug(f"答复成形跳过（回退原答复）: {_ac_e}")
    # 2026-10-27 真机 df20ffb3 根因: final_answer 若是在**循环外**兜底填上的
    # (LLM 总结 / 工具结果 / 机械交代), 循环内那几个 `_ledger_log_final_answer()`
    # 早已跑过且当时 final_answer 为空 → DB 里零 assistant 行, `-c` 续接、
    # 历史回看、UI 全都看不到这轮到底说了什么。这里收尾前补落一次
    # (内容去重, 重复调用零副作用)。
    try:
        _ledger_log_final_answer()
    except Exception as _lf_e:
        logger.debug(f"收尾 final_answer 落库跳过: {_lf_e}")

    # 修② (2026-11-04, P0-2): 出口证据 — 编排层「零产出禁放行」门需要知道
    # 「本节点真写了哪些文件 / 验证器是否通过」。数据源异常 → 不挂键, 门跳过。
    _oe = _collect_output_evidence(ctx)

    # 2026-12-19: 用户拍板 — 取消 goal-continue 弹窗，不再在 CLI 弹出确认对话框。
    # 改为在 answer_card 总结末尾直接提醒（answer_card.render_card 已在【没做】后
    # 加「前面还有N项任务未完成，要不要继续完成？」）。core 零 UI：不再设
    # clarification_options / clarification_question（针对 goal-continue）。
    _mount_quality_check_confirm(ctx, _exit)
    _goal_continue = False
    _goal_task_label = ""
    _gc_retries = 0
    ctx._goal_continue_reason = ""
    ctx._goal_continue_pending = []
    ctx._goal_continue_last_line = ""

    # 2026-12-03 Phase2: 规格进展度透传（统一进展信号）— 外层循环据此判
    # "有进展"而非只看 success 次数；无 spec 时 ratio=0 不误杀。
    # 2026-12-07: repo_root=os.getcwd() — 外层循环进展信号同口径
    from core.multi_agent_v2.agents.spec_evidence import build_spec_evidence
    _spec_evidence = build_spec_evidence(ctx, os.getcwd())
    # 2026-12-07: repo_root=os.getcwd() + 证据面对账 (SpecEvidence) — QC 口径
    _spec_snap = getattr(ctx, "spec_snapshot", None)
    _spec_evidence_now = _spec_evidence
    _spec_prog = spec_progress(_spec_snap, _deliverable_text(ctx), repo_root=os.getcwd(),
                               evidence=_spec_evidence_now)
    # 外层循环进展信号（与 QC 同源，保留 getattr 口径）
    _spec_prog_outer = spec_progress(getattr(ctx, "spec_snapshot", None), _deliverable_text(ctx),
                                     repo_root=os.getcwd(), evidence=_spec_evidence)
    # 2026-12-13: 交付后整体体检（巡检）—— 三道途中考官放行后的最后一遍整体回看。
    # 只产报告、不改 exit_reason（定稿后不凭空多一道能推翻前面裁决的硬门）；
    # 报告进返回值 + 账本，供外层循环 / CLI / -c 续接查看「这一坨交付物到底行不行」。
    try:
        from .spec_evidence import delivery_patrol_report as _delivery_patrol_report

        _patrol = _delivery_patrol_report(
            _spec_snap, _deliverable_text(ctx), repo_root=os.getcwd(),
            evidence=_spec_evidence_now, tool_results=getattr(ctx, "tool_results", None),
        )
        ctx.delivery_patrol = _patrol
        if _patrol.get("verdict") != "PASS":
            _ledger_log(
                "system",
                f"交付后整体体检 {_patrol['verdict']}: {_patrol['summary']}",
                tool="delivery_patrol",
                tool_success=_patrol["verdict"] != "FAIL",
            )
    except Exception as _dp_e:
        logger.debug(f"交付后整体体检跳过: {_dp_e}")
        _patrol = {"enabled": False, "verdict": "PASS", "summary": "", "checklist": []}
    return {
        "success": _result_success(ctx.final_answer, _exit),
        "spec_progress": _spec_prog,
        "delivery_patrol": _patrol,
        "answer": ctx.final_answer,
        "answer_display": _strip_empty_reply_sentinel(
            _answer_display or ctx.final_answer
        ),
        "answer_card": _answer_card.to_dict() if _answer_card is not None else None,
        "iterations": ctx.react_depth,
        "tool_results": ctx.tool_results,
        "exit_reason": _exit,
        # 2026-11-20: 任务结束「是否继续执行 <task>?」确认弹窗数据 (core 零 UI, CLI 消费;
        # 未完成 + 主代理 + 非验证/契约门时置 True, 同挂 clarification_options)。
        "goal_continue": _goal_continue,
        "goal_continue_task": _goal_task_label,
        # CLI 选「继续」续跑时据此 +1 塞回 goal_continue_followup ContextVar (封顶 _GOAL_CONTINUE_CAP)
        "goal_continue_retries": _gc_retries,
        # 2026-12-18 P0-A: 判词槽 — 「哪条没通过」（账本对账 reasons / exit 归因）+
        # 剩余未做清单。CLI 续跑指令带上它，治"拿 40 字 label 盲续"。无判词时为空。
        "goal_continue_reason": getattr(ctx, "_goal_continue_reason", "") or "",
        "goal_continue_pending": getattr(ctx, "_goal_continue_pending", []) or [],
        # 2026-12-18 P0-B: 末句槽 — 上轮收尾时 agent 最后一句（停在哪个断点），
        # CLI 续跑指令据此 + 「别重问」约束。无收尾句时为空。
        "goal_continue_last_line": getattr(ctx, "_goal_continue_last_line", "") or "",
        # B (2026-10-20): 挂起原因透传 (first_call_timeout 等) — spawn 写进 _llm_suspended,
        # 主代理/续接侧据此区分"provider 慢"与"真的不可用"。
        "llm_suspended_cause": getattr(ctx, "_llm_suspended_cause", ""),
        "first_call_budget": getattr(ctx, "_first_call_budget", 0.0),
        # 方案②: 终态 phase (轮末查表推进的最终值) — 供 spawn 同步到 SubagentSession.phase
        "phase": getattr(ctx, "phase", "exploring"),
        "diagnostic": ctx.last_error or "",
        "error": ctx.last_error or "",
        # 2026-10-07 P1+P2: 澄清结构化选项透传 (CLI popups 单轮弹窗消费; 无中断时为 None)
        "clarification_options": getattr(ctx, "clarification_options", None),
        "clarification_question": getattr(ctx, "clarification_question", None),
        # 2026-12-20: 弹窗进度核对块 (契约门/收尾兜底弹窗挂, CLI 渲染 ✅/❌/▶;
        # 无弹窗时 None, 消费方需容忍缺失)
        "clarification_progress": getattr(ctx, "clarification_progress", None),
        # 2026-11-30: 等待来源标记 — user_clarification / system_error，供 driver 层区分
        # 用户确认（等待并 resume） vs 系统错误（报告/重试）
        "waiting_source": getattr(ctx, "waiting_source", None),
        # 2026-11-11: 验证/契约门预算用尽挂弹窗标记 (CLI 侧 select_option 分支消费;
        # 选「继续」后 _verification_blocked_retries 已 +1, 二次弹窗不再挂)
        "verification_blocked": getattr(ctx, "_verification_blocked", False),
        "verification_blocked_retries": getattr(
            ctx, "_verification_blocked_retries", 0
        ),
        # 修② (P0-2): 零产出禁放行证据键 (数据源异常时 _oe 为空 → 不挂键)
        **_oe,
    }


def _append_execution_flow_snapshot(
    ctx, task_description: str, exit_reason: str
) -> None:
    """任务完成时，把完整执行流程页面作为 execution_flow 快照条目落账本。

    C11 /switch 切换会话时，session_handler.py 检测 kind="execution_flow" 条目，
    直接按结构化字段渲染完整页面，无需从碎片工具条目重组。
    向后兼容：历史数据无 execution_flow 时回退原来的碎片重组渲染。

    方案 B（2026-11-20 用户确认）：不存时间戳，只存结构化汇总数据。
    """
    try:
        from core.memory.conversation_ledger import append_entry

        _uid = str(getattr(ctx, "user_id", "") or "") or "default_user"
        _sid = str(
            getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or ""
        )

        # 收集任务列表（从 tool_results）
        _tasks = []
        _tool_results = getattr(ctx, "tool_results", None) or []
        for _tr in _tool_results:
            if isinstance(_tr, dict):
                _tasks.append(
                    {
                        "name": str(_tr.get("task", "") or "")[:100],
                        "time": str(_tr.get("ts", "") or "")[:16],
                        "tool": str(_tr.get("tool", "") or ""),
                        "input": str(_tr.get("input", "") or "")[:200],
                        "output": str(_tr.get("output", "") or "")[:200],
                        "result": str(_tr.get("result", "") or "")[:200],
                        "status": (
                            "success"
                            if _tr.get("success")
                            else "failed" if _tr.get("success") is False else "unknown"
                        ),
                    }
                )

        # 思考状态（来自 spinner 活动，如可用）
        _thinking = {
            "think_s": 0,
            "tools": 0,
            "success": 0,
            "failed": 0,
            "subagent": 0,
            "round": int(getattr(ctx, "react_depth", 0)),
            "max_round": 10,
        }
        try:
            from core.ui.spinner import activity as _spinner_activity

            _sp = _spinner_activity()
            if isinstance(_sp, dict):
                _thinking["think_s"] = int(_sp.get("think_s", 0))
                _thinking["tools"] = int(_sp.get("tools", 0))
                _thinking["success"] = int(_sp.get("success", 0))
                _thinking["failed"] = int(_sp.get("failed", 0))
                _thinking["subagent"] = int(_sp.get("subagent", 0))
        except Exception:
            pass

        # 记忆注入（来自 context_compactor，如可用）
        _memory_inject = {
            "total_chars": 0,
            "short_term": 0,
            "profile": 0,
            "agent_notes": 0,
            "vector": 0,
        }
        try:
            from core.memory.context_compactor import context_budget

            _cb = getattr(context_budget, "_last_inject", None) or {}
            if isinstance(_cb, dict):
                _memory_inject = {
                    "total_chars": int(_cb.get("total_chars", 0)),
                    "short_term": int(_cb.get("short_term", 0)),
                    "profile": int(_cb.get("profile", 0)),
                    "agent_notes": int(_cb.get("agent_notes", 0)),
                    "vector": int(_cb.get("vector", 0)),
                }
        except Exception:
            pass

        _meta = {
            "task_name": str(task_description)[:200],
            "thinking": _thinking,
            "session_status": str(exit_reason),
            "saved_result": str(getattr(ctx, "saved_result", "") or ""),
            "memory_inject": _memory_inject,
            "work_memory": str(getattr(ctx, "work_memory", "") or "")[:300],
            "react_mode": str(getattr(ctx, "react_mode", "纯 ReAct 模式（无 plan）")),
            "tasks": _tasks,
        }

        _content = str(getattr(ctx, "final_answer", "") or "")

        append_entry(
            _uid,
            _sid,
            "system",
            content=_content,
            task=str(task_description)[:200],
            kind="execution_flow",
            meta=_meta,
            full=True,
        )
    except Exception as e:
        logger.debug(f"执行流程快照落账跳过: {e}")


def _collect_output_evidence(ctx) -> dict:
    """修② (2026-11-04, P0-2): 出口证据单一来源 — 供编排层零产出禁放行门消费。

    - did_write_paths: 本次 run 真写成功的文件路径
      (completion_contract._written_paths: 工具账本里成功过的 write_file/edit_file);
    - verification_pass: 是否存在 verdict=pass 的验证器记录
      (verify_claim.latest_verification, 「改动之后有通过的验证器记录」口径);
    - tool_timeouts: 本次 run 里「预算到点」的工具调用（2026-11-15 P2）——
      编排层据此判「节点是被 timeout 砍的」，重派时给「加大 timeout」的定向指令，
      而不是让模型从头重做一遍。

    数据源异常 → 返回 {} (出口不挂键 → 编排 gate 判「无证据」跳过, 宁漏勿误杀)。
    """
    try:
        from core.multi_agent_v2.agents.completion_contract import _written_paths
        from core.multi_agent_v2.agents.verify_claim import latest_verification

        _tool_results = getattr(ctx, "tool_results", None) or []
        _v = latest_verification(_tool_results)
        out = {
            "did_write_paths": _written_paths(_tool_results),
            "verification_pass": bool(_v and _v.get("verdict") == "pass"),
        }
        _tm = getattr(ctx, "_tool_timeouts", None)
        if _tm:
            out["tool_timeouts"] = list(_tm)[-10:]
        # 2026-12-03 (数据引用门自复核, 发现⑧): 门拒收/自复核放行事件透传给编排层 /
        # LoopManager → /goal status + Hermes 报告「质检门修改记录与统计」。
        _gev = getattr(ctx, "_gate_events", None)
        if _gev:
            out["gate_events"] = list(_gev)[-10:]
            out["gate_stats"] = {
                "rejected": sum(1 for _e in _gev if _e.get("kind") == "rejected"),
                "misjudgment_self_release": sum(
                    1 for _e in _gev if _e.get("kind") == "misjudgment_self_release"
                ),
                "total": len(_gev),
            }
        return out
    except Exception:
        return {}


# ── 对外入口薄壳: 中断/异常也一定落盘 (2026-10-27 环境即记忆·第一步) ─────────
async def run_react_guarded(task_description: str, **kwargs) -> dict:
    """`run_react` 的**带兜底**入口 —— 中断/异常也一定落盘。

    为什么不给 `run_react` 本身套壳: 它是几千行的主循环, 套壳要么加一层缩进
    （纯噪音、高风险）, 要么改名（大量守卫按名字读源码/签名, 会集体误报）。
    所以保留 `run_react` 原名，另开一个薄壳给真正的调用入口用。

    薄壳只做一件事 —— 异常/取消时把**已经产生的**状态落盘，然后原样抛出，
    不改变任何现有语义。

    覆盖路径：
      - Ctrl-C → asyncio 取消 → `CancelledError`（BaseException，`except Exception` 拦不住）
      - `KeyboardInterrupt` 直接打断
      - 其它未捕获异常

    不覆盖：`SIGKILL`（进程被内核直接杀掉，任何 Python 代码都跑不到）——
    那条路靠每轮 `run_state.checkpoint` 已落盘的痕迹兜底。
    """
    try:
        # 必须按关键字转发: 子代理相关守卫把 run_react 换成 `async def fake(**kw)`,
        # 位置参传进去会 TypeError；真实调用点也全是关键字形式。
        return await run_react(task_description=task_description, **kwargs)
    except BaseException as _exc:
        _ctx = _ACTIVE_RUN_CTX.get()
        if _ctx is not None and not getattr(_ctx, "_run_state_persisted", False):
            try:
                _persist_run_state(_ctx, task_description, _reason_from_exc(_exc))
            except Exception:
                logger.debug("中断兜底落盘失败", exc_info=True)
        raise
    finally:
        # 复位 ContextVar（嵌套 run 时 reset 回外层 ctx；token 存在 ctx 上）
        _cur = _ACTIVE_RUN_CTX.get()
        _tok = getattr(_cur, "_run_ctx_token", None) if _cur is not None else None
        if _tok is not None:
            try:
                _ACTIVE_RUN_CTX.reset(_tok)
            except Exception:
                pass


# 2026-11-20 Part A: 任务结束「是否继续执行 <task>?」确认弹窗真实实现
# 见模块上方的 _mount_goal_continue_confirm (本工作线补齐, 原 TEMP-STUB 已移除)。
