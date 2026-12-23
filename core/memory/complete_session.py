"""Complete Session Artifact — 会话收尾落一份人读完整会话档案 (P0, 2026-10-18)

会话"结果"分散在 5 层存储 (session.md / conversation_log / final_answer /
SQLite / JSONL 账本), 翻"当时完整聊了啥"拼不全。本模块在收尾时把
用户原话 + 工具流水 + 最终回答 + 涉及文件 + 退出原因 组装成一份
artifacts/complete.md, 一次读全。

数据源:
  - JSONL 账本 (conversation_ledger.recent) — 本会话的 user/assistant/tool 行
  - tool_args 路径 (conversation_summary._extract_paths) — 涉及文件
  - task / final_answer / exit_reason — 收尾入参

零 LLM (确定性), 账本取不到时退化为仅用 task+final_answer (不抛不脑补)。
coordinator.finalize 主代理路径调 build_complete_session →
session_manager.record_artifact("complete", ...) 落盘, 异常不阻塞收尾。
"""

import logging
import re
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# 工具流水行: 成功/失败标记 + 工具名 + args 摘要
_TOOL_OK = "✅"
_TOOL_FAIL = "❌"

# 账本最多取本会话 N 条 (防超长会话撑爆档案)
_LEDGER_LIMIT = 60


def _tool_line(e: Dict) -> Optional[str]:
    """把一条 role=tool 的账本条目渲染成流水行。"""
    tool = str(e.get("tool", "")).strip()
    if not tool:
        return None
    ok = e.get("tool_success")
    if ok is True:
        mark = _TOOL_OK
    elif ok is False:
        mark = _TOOL_FAIL
    else:
        mark = "·"
    args = str(e.get("tool_args", "")).strip()
    line = f"{mark} {tool}"
    if args:
        line += f" ({args[:120]})"
    return line


def build_complete_session(user_id: str, session_id: str, task: str,
                           final_answer: str, exit_reason: str = "",
                           interrupted: bool = False,
                           limit: int = _LEDGER_LIMIT) -> str:
    """组装一份完整会话 markdown 档案。

    永不抛: 账本取不到/异常 → 退化为仅用 task + final_answer + exit_reason,
    不脑补、不阻塞收尾。
    """
    entries: List[Dict] = []
    try:
        from core.memory.conversation_ledger import recent
        if user_id:
            entries = recent(user_id, limit=limit, session_id=session_id or "")
    except Exception as e:
        logger.debug(f"complete_session 取账本失败: {e}")

    # 涉及文件: 从账本 tool_args + final_answer 抽路径 (复用 conversation_summary 单一来源)
    relevant_files: List[str] = []
    try:
        from core.memory.conversation_summary import _extract_paths
        _text_pool = " ".join(
            f"{str(e.get('tool_args', ''))} {str(e.get('content', ''))}"
            for e in entries
        ) + " " + (final_answer or "")
        relevant_files = _extract_paths(_text_pool)
    except Exception:
        relevant_files = []

    # 用户原话: 账本 role=user 行 (去重保序)
    user_lines: List[str] = []
    for e in entries:
        if str(e.get("role", "")) == "user":
            c = str(e.get("content", "")).strip()
            if c and c not in user_lines:
                user_lines.append(c[:300])

    # 工具流水: 账本 role=tool 行 (连续去重)
    tool_lines: List[str] = []
    for e in entries:
        if str(e.get("role", "")) == "tool":
            line = _tool_line(e)
            if line and (not tool_lines or tool_lines[-1] != line):
                tool_lines.append(line)

    fa = (final_answer or "").strip()
    state = "任务在途（未完成）" if (interrupted or not exit_reason or exit_reason in
                                      ("interrupted", "aborted", "canceled", "cancelled")) \
        else ("已完成" if exit_reason in
              ("plan_completed", "completed_with_answer",
               "agent_declared_complete", "deliverable_complete")
              else "收尾")

    lines: List[str] = []
    lines.append(f"# 完整会话: {task[:80]}")
    lines.append("")
    lines.append(f"- **状态**: {state}")
    lines.append(f"- **退出原因**: {exit_reason or '(无)'}")
    lines.append(f"- **会话 ID**: {session_id or '(未指定)'}")
    lines.append("")
    lines.append("## 用户原话")
    lines += [f"- {u}" for u in user_lines] if user_lines else ["- (无)"]
    lines.append("")
    lines.append("## 工具流水")
    lines += [f"- {t}" for t in tool_lines] if tool_lines else ["- (无)"]
    lines.append("")
    lines.append("## 涉及文件")
    lines += [f"- {p}" for p in relevant_files] if relevant_files else ["- (无)"]
    lines.append("")
    lines.append("## 最终回答")
    lines.append(fa if fa else "(无)")
    lines.append("")
    return "\n".join(lines).rstrip()


def record_complete_session(user_id: str, session_id: str, task: str,
                            final_answer: str, exit_reason: str = "",
                            interrupted: bool = False) -> Optional[str]:
    """build + 落档 (coordinator.finalize 调用的便捷入口)。

    永不抛: 落盘失败/异常 → 返回 None, 不阻塞会话收尾。
    """
    try:
        md = build_complete_session(user_id, session_id, task, final_answer,
                                    exit_reason=exit_reason,
                                    interrupted=interrupted)
        from core.memory.session_manager import get_session_manager
        return get_session_manager().record_artifact("complete", md)
    except Exception as e:
        logger.debug(f"complete_session 落档失败: {e}")
        return None
