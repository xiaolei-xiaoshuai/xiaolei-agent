"""Conversation Summary Builder — 结构化会话摘要（LLM 精炼 + 确定性兜底）

修复 "原文复读机" (V2 诊断报告 P0):
  coordinator.finalize 过去只把 `final_answer[:500]` 当摘要写进 session,
  不含任何结构化提取 (用户诉求 / 已完成动作 / 涉及文件 / 报错 / 最后几轮),
  导致长期记忆 key_points 恒为空、跨会话续做拿不到"上轮到底改了哪些文件"。

数据源: conversation_ledger (全量对话账本, role=tool 行带 tool/args 元数据,
  见 conversation_ledger._ledger_log 落账)。相对 STM 的优势: 保留工具调用
  与关键参数, 才能答"之前改了什么文件 / 跑了什么命令"。

兜底策略: 对标 Hermes agent/context_compressor._build_static_fallback_summary
  - LLM 可用 → 顶部加一段 2-3 句精炼叙述, 确定性结构段仍作 floor
  - LLM 不可用 / 超时 / 异常 → 纯确定性结构段 (零 LLM, 永不阻塞主流程)

对外入口:
  - `build_conversation_summary(...)` (async, 供 coordinator.finalize 调用)
  - `build_conversation_summary_sync(...)` (非 async 调用点 / 测试用)
  - `_summarize_entries(...)` + `render_summary(...)` (纯函数, 便于 hermetic 测试)
"""

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# 任务类型 8-flag 判定占位串 — LLM 对 react_core L330-358 的判定调用返回
# "0,0,0,0,0,0,0,0" (N 个 0/1 逗号分隔)。mock/降级态下该串若被误当
# _llm_narrative 的 LLM 精炼叙述, session.md 的 ## 摘要 段就变成 8 个 0
# (2026-10-18 会话体检实测 51% 会话中招)。对齐既有 [LLM_MOCK] 检测语义:
# 命中即判"LLM 不可用", 走确定性兜底, 不把垃圾写进摘要。
# 固定 8 项 + 每项只能是 0/1 (数字 2-8 是正常内容, 不命中)。
_FLAG_POLLUTION_RE = re.compile(r"^[01](?:,[01]){7}$")

# 已知文件扩展名 (相对路径判"是文件不是裸目录"用)
_KNOWN_EXT = (
    "py", "js", "ts", "tsx", "jsx", "mjs", "cjs", "json", "yaml", "yml",
    "toml", "ini", "cfg", "conf", "sh", "sql", "html", "htm", "css", "vue",
    "java", "kt", "go", "rs", "c", "cpp", "h", "lock", "md", "txt",
)
# 路径形 token: 最长连续 [\w.\-/] 片段 (含 CJK), 再用规则过滤 (见 _extract_paths)
_PATH_TOKEN_RE = re.compile(r"[\w.\-/]+", re.UNICODE)
# 报错 / 阻塞信号 (中英)
_ERR_RE = re.compile(
    r"(?i)\b(error|err|fail(?:ed|ure)?|exception|traceback|timeout|timed out|"
    r"fatal|not found|no such|permission denied)\b"
    r"|错误|失败|异常|报错|崩溃|超时|不存在|被拒|无权限"
)
_INFLIGHT_EXIT = {"interrupted", "aborted", "canceled", "cancelled", "user_cancel", "user_aborted"}
# 完成型 exit_reason (对标 react_core.py:2745): 出现这些即"任务已完成",
# 用来覆盖 pending_tool_calls 残留信号 —— 治"completed_with_answer 却误标在途"。
_COMPLETED_EXIT = {
    "plan_completed", "completed_with_answer",
    "agent_declared_complete", "deliverable_complete",
}


def _extract_paths(text: str) -> List[str]:
    """从文本里抽路径 (去重保序, 上界 12)。

    取最长路径形 token 后按规则过滤, 避免"绝对正则从中间 / 处截断"产生的
    碎片 (旧实现会把 ponytail/benchmarks 切成 /benchmarks):
      - 跳过含 // 的 URL
      - 须 ≥2 段 (丢弃 /foo 残片)
      - 绝对路径保留; 相对路径须末段带已知扩展名 (文件, 非裸目录)
    """
    out: List[str] = []
    for tok in _PATH_TOKEN_RE.findall(text or ""):
        tok = tok.rstrip("./")          # 句尾句号 / 尾斜杠不属于路径
        if not tok or "//" in tok:
            continue
        segs = [s for s in tok.split("/") if s]
        if len(segs) < 2:
            continue
        last = segs[-1]
        has_ext = "." in last and last.rsplit(".", 1)[-1].lower() in _KNOWN_EXT
        if tok.startswith("/") or has_ext:
            if tok not in out:
                out.append(tok)
    return out[:12]


def _summarize_entries(entries: List[Dict], task: str, final_answer: str,
                       exit_reason: str = "", interrupted: bool = False,
                       pending_tool_calls: int = 0) -> Dict[str, Any]:
    """从账本条目里抽确定性结构化锚点 (零 LLM)。

    entries: conversation_ledger 条目, 每条 {ts, session_id, role, content, task},
      role="tool" 额外带 {tool, tool_success, tool_args}。
    返回: user_asks / completed / relevant_files / blockers /
      last_dropped_turns / active_task / in_flight。
    """
    user_asks: List[str] = []
    completed: List[str] = []
    blockers: List[str] = []
    relevant_files: List[str] = []
    last_turns: List[str] = []

    for e in entries:
        role = str(e.get("role", ""))
        content = str(e.get("content", "")).strip()
        args = str(e.get("tool_args", "")).strip()
        tool = str(e.get("tool", "")).strip()
        tool_success = e.get("tool_success")

        # 涉及文件: 工具参数 + 正文里的路径
        for p in _extract_paths(f"{args} {content}"):
            if p not in relevant_files:
                relevant_files.append(p)

        if role == "user" and content:
            if content not in user_asks:
                user_asks.append(content[:200])
            # 用户原话不当阻塞源 (防"为什么报错"类误伤), 只进 用户诉求
        elif role == "assistant" and content:
            # 连续去重: 账本可能把同一条最终回答在多个出口重复落账 (react_core 4 处
            # _ledger_log assistant), 相邻相同只留一条, 防摘要变复读。
            _c = content[:150]
            if not completed or completed[-1] != _c:
                completed.append(_c)
            if _ERR_RE.search(content):
                b = content[:150]
                if b not in blockers:
                    blockers.append(b)
        elif role == "tool":
            if tool_success is True:
                desc = f"✅ {tool or 'tool'}"
                if args:
                    desc += f" ({args[:100]})"
                if not completed or completed[-1] != desc:
                    completed.append(desc)
            elif tool_success is False:
                blk = f"❌ {tool or 'tool'}: {content[:150]}"
                if blk not in blockers:
                    blockers.append(blk)
            elif _ERR_RE.search(content):
                # 无成功标记的工具条目仍扫报错关键字 (不与前两类重复)
                if content[:150] not in blockers:
                    blockers.append(content[:150])

        if content:
            # 连续去重 (同 completed): 相邻完全相同的轮次只留一条
            _line = f"{role.upper()}: {content[:150]}"
            if not last_turns or last_turns[-1] != _line:
                last_turns.append(_line)
                del last_turns[:-8]

    # 最终回答也贡献涉及文件
    for p in _extract_paths(final_answer or ""):
        if p not in relevant_files:
            relevant_files.append(p)

    _exit_l = str(exit_reason).lower()
    if _exit_l in _COMPLETED_EXIT:
        in_flight = False  # 明确完成 → 即便 pending_tool_calls 有残留也不算在途
    else:
        in_flight = bool(
            interrupted
            or pending_tool_calls > 0
            or _exit_l in _INFLIGHT_EXIT
        )
    active_task = (task or "").strip()[:120] or (user_asks[-1] if user_asks else "")

    return {
        "user_asks": user_asks[:5],
        "completed": completed[:12],
        "relevant_files": relevant_files[:12],
        "blockers": blockers[:5],
        "last_dropped_turns": last_turns,
        "active_task": active_task,
        "in_flight": in_flight,
    }


def render_summary(anchors: Dict[str, Any], task: str, final_answer: str,
                   narrative: Optional[str] = None,
                   max_final: int = 600) -> str:
    """把结构化锚点渲染成 markdown 摘要 (含 final_answer 尾部, 信息不丢)。"""
    a = anchors or {}

    def _bullets(items: List[str], empty: str = "（无）") -> List[str]:
        return [f"- {i}" for i in items] if items else [f"- {empty}"]

    lines: List[str] = ["# 会话摘要", ""]
    if a.get("in_flight"):
        lines.append("## 当前状态：任务在途（未完成）")
        lines.append(f"- 任务：{a.get('active_task') or task or '(未知)'}")
        lines.append("")
    if narrative:
        lines += ["## 摘要", str(narrative).strip(), ""]
    else:
        lines += ["_（确定性摘要：LLM 精炼不可用，以下为结构化提取）_", ""]
    lines += ["## 用户诉求", *_bullets(a.get("user_asks", []))]
    lines.append("")
    lines.append("## 已完成动作")
    lines += [f"{i}. {c}" for i, c in enumerate(a.get("completed", []), start=1)] \
        if a.get("completed") else ["- （无）"]
    lines.append("")
    lines += ["## 涉及文件", *_bullets(a.get("relevant_files", []))]
    lines.append("")
    lines += ["## 阻塞 / 报错", *_bullets(a.get("blockers", []))]
    lines.append("")
    if a.get("last_dropped_turns"):
        lines.append("## 最后 8 轮")
        lines += [f"- {t}" for t in a["last_dropped_turns"]]
        lines.append("")
    fa = (final_answer or "").strip()
    if fa:
        if len(fa) > max_final:
            fa = fa[:max_final] + " …"
        lines += ["## 最终回答", fa, ""]
    return "\n".join(lines).rstrip()


async def _llm_narrative(anchors: Dict[str, Any], task: str,
                         final_answer: str) -> Optional[str]:
    """尽力调用 LLM 生成 2-3 句精炼叙述；任何异常返回 None (走确定性兜底)。"""
    try:
        from ..engine.llm_backend import get_llm_router
        router = get_llm_router()
        if not router:
            return None
        a = anchors or {}
        ctx: List[str] = []
        if a.get("user_asks"):
            ctx.append("用户诉求: " + "; ".join(a["user_asks"][:3]))
        if a.get("completed"):
            ctx.append("已完成: " + "; ".join(a["completed"][:6]))
        if a.get("relevant_files"):
            ctx.append("涉及文件: " + ", ".join(a["relevant_files"][:6]))
        if a.get("blockers"):
            ctx.append("阻塞/报错: " + "; ".join(a["blockers"][:3]))
        if (final_answer or "").strip():
            ctx.append("最终回答(节选): " + final_answer.strip()[:500])
        prompt = "任务: " + ((task or "(未知)").strip()[:120]) + "\n\n" + "\n".join(ctx)
        result = await router.simple_chat(
            user_message=prompt,
            system_prompt="你是精炼的中文总结助手。用 2-3 句话总结本次会话做了什么、"
                          "结论/当前状态。只输出叙述本身，不要标题或列表。",
            temperature=0.2,
            max_tokens=300,
        )
        narrative = (result or "").strip()
        # 对标 plan_manager/task_progress 的 [LLM_MOCK] 子串检测: mock/占位
        # 串当"LLM 不可用", 走确定性兜底, 不把垃圾写进摘要。
        if not narrative or "[LLM_MOCK]" in narrative:
            return None
        # 8-flag 判定占位串 (react_core 任务类型判定的 mock 返回值) 同样
        # 当"LLM 不可用", 防摘要段变成 "0,0,0,0,0,0,0,0"。
        if _FLAG_POLLUTION_RE.match(narrative):
            return None
        return narrative
    except Exception as e:
        logger.debug(f"LLM 会话叙述不可用: {e}")
        return None


async def build_conversation_summary(user_id: str, session_id: str,
                                     task: str, final_answer: str,
                                     exit_reason: str = "",
                                     interrupted: bool = False,
                                     pending_tool_calls: int = 0,
                                     limit: int = 40) -> str:
    """主入口 (async): 从账本取当前会话条目 → 结构化锚点 → LLM 精炼 → markdown。

    永不抛异常: 账本取不到/LLM 挂 → 降级为纯确定性摘要。
    """
    entries: List[Dict] = []
    try:
        from core.memory.conversation_ledger import recent
        if user_id:
            entries = recent(user_id, limit=limit, session_id=session_id or "")
    except Exception as e:
        logger.debug(f"会话摘要取账本失败: {e}")

    anchors = _summarize_entries(entries, task, final_answer,
                                 exit_reason=exit_reason,
                                 interrupted=interrupted,
                                 pending_tool_calls=pending_tool_calls)
    narrative = await _llm_narrative(anchors, task, final_answer)
    return render_summary(anchors, task, final_answer, narrative=narrative)


def build_conversation_summary_sync(user_id: str, session_id: str,
                                   task: str, final_answer: str,
                                   exit_reason: str = "",
                                   interrupted: bool = False,
                                   pending_tool_calls: int = 0,
                                   limit: int = 40) -> str:
    """同步包装 (非 async 调用点 / 测试用)。

    镜像 short_term_memory._llm_summarize 的循环处理; 任何异常都降级为
    纯确定性摘要, 绝不把调用点搞挂。
    """
    async def _c() -> str:
        return await build_conversation_summary(
            user_id, session_id, task, final_answer,
            exit_reason=exit_reason, interrupted=interrupted,
            pending_tool_calls=pending_tool_calls, limit=limit)

    def _deterministic_only() -> str:
        anchors = _summarize_entries([], task, final_answer,
                                     exit_reason=exit_reason,
                                     interrupted=interrupted,
                                     pending_tool_calls=pending_tool_calls)
        return render_summary(anchors, task, final_answer)

    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _pool:
                return _pool.submit(asyncio.run, _c()).result(timeout=60)
        return loop.run_until_complete(_c())
    except RuntimeError:
        try:
            return asyncio.run(_c())
        except Exception as e:
            logger.debug(f"会话摘要 async 调用失败, 走确定性兜底: {e}")
            return _deterministic_only()
    except Exception as e:
        logger.debug(f"会话摘要同步包装失败, 走确定性兜底: {e}")
        return _deterministic_only()
