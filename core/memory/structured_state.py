"""结构化状态传递（工程化能力档3，2026-12-04）。

对标 12-03 OpenCode 对比的第 5 条：把"已完成文件 / 最后一次失败命令+退出码
+失败项 / 当前阻塞点"做成结构化字段，替代会被折叠摘要糊掉的自然语言。

数据源是 conversation_ledger 的真实工具流水（tool/tool_success/tool_args/
content 元数据），不是 LLM 摘要 —— 诚实、可追溯、折叠不丢。
纯函数从 entries 提取，不依赖文件系统/LLM，便于单测。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# 退出码 / 失败信号
_EXIT_CODE_RE = re.compile(r"(?:exit(?:\s+code)?|退出码|EXIT_CODE)\s*[:=]?\s*(-?\d+)", re.I)
_FAIL_SIGNAL_RE = re.compile(
    r"Traceback|AssertionError|FAILED|Error:|Exception|非零|non-zero|exit\s+[1-9]|"
    r"exit\s+code\s+[1-9]|命令失败|执行失败",
    re.I,
)
_WRITE_TOOLS = frozenset({"write_file", "edit_file"})
_SHELL_TOOLS = frozenset({"execute_shell", "execute_python", "shell"})
_PATH_IN_ARGS_RE = re.compile(r"(?:path|file)\s*[:=]\s*[`'\"]?([^\s,`'\"]+)", re.I)
_CMD_IN_ARGS_RE = re.compile(r"(?:command|cmd)\s*[:=]\s*(.+)", re.I)


def _entry_tool(e: Dict) -> str:
    return str(e.get("tool") or "").strip()


def _entry_args(e: Dict) -> str:
    return str(e.get("tool_args") or "").strip()


def extract_written_files(entries: List[Dict], limit: int = 20) -> List[str]:
    """从工具流水提取成功写入/编辑的文件路径（去重、保序、末次为准）。"""
    out: List[str] = []
    for e in entries or []:
        if _entry_tool(e) not in _WRITE_TOOLS:
            continue
        if e.get("tool_success") is False:
            continue
        args = _entry_args(e)
        m = _PATH_IN_ARGS_RE.search(args)
        if not m:
            # 兜底：从 content 里找 path=
            m = _PATH_IN_ARGS_RE.search(str(e.get("content") or ""))
        path = m.group(1).strip().strip("`'\"") if m else ""
        if path and path not in out:
            out.append(path)
        if len(out) >= limit:
            break
    return out


def _extract_exit_code(e: Dict) -> Optional[int]:
    blob = _entry_args(e) + "\n" + str(e.get("content") or "")
    m = _EXIT_CODE_RE.search(blob)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def extract_last_failure(entries: List[Dict]) -> Dict[str, Any]:
    """提取最后一次失败的命令/工具：命令、退出码、失败信号、摘要。

    判定失败 = 工具流水里 tool_success=False，或 shell 类工具内容含失败信号
    且退出码非 0。取时间上最后一次（entries 按时间正序，倒着扫）。
    """
    result: Dict[str, Any] = {"command": "", "exit_code": None, "signals": [], "summary": ""}
    for e in reversed(list(entries or [])):
        tool = _entry_tool(e)
        content = str(e.get("content") or "")
        args = _entry_args(e)
        failed = e.get("tool_success") is False
        signals = [s for s in (_FAIL_SIGNAL_RE.findall(content) or [])]
        code = _extract_exit_code(e)
        is_shell = tool in _SHELL_TOOLS
        if not (failed or (is_shell and signals)):
            continue
        if not tool:
            continue
        m = _CMD_IN_ARGS_RE.search(args)
        command = m.group(1).strip().strip("`'\"") if m else ""
        if not command:
            command = args[:160] or content[:120]
        result = {
            "command": command[:200],
            "exit_code": code if code is not None else (1 if failed else None),
            "signals": list(dict.fromkeys(s.strip() for s in signals))[:5],
            "summary": content[:300],
            "tool": tool,
        }
        break
    return result


def extract_blocker(entries: List[Dict], exit_reason: str = "") -> str:
    """当前阻塞点：优先用显式 exit_reason，否则取最后一条失败工具的信号。"""
    if exit_reason:
        return str(exit_reason)[:120]
    fail = extract_last_failure(entries)
    if fail.get("signals"):
        return "、".join(fail["signals"][:3])
    if fail.get("command"):
        return f"上次工具失败: {fail['command'][:100]}"
    return ""


def build_structured_state_block(
    entries: List[Dict], exit_reason: str = "", max_chars: int = 1200,
) -> str:
    """渲染注入续接 prompt 的结构化状态块。无实质内容返回空串。"""
    written = extract_written_files(entries)
    failure = extract_last_failure(entries)
    blocker = extract_blocker(entries, exit_reason)
    if not written and not failure.get("command") and not blocker:
        return ""
    lines = [
        "<结构化续接状态>",
        "（以下来自会话真实工具流水，非摘要，直接据此补缺、不要从头重做）：",
    ]
    if written:
        lines.append("- 已完成文件: " + ", ".join(written))
    if failure.get("command"):
        code = failure.get("exit_code")
        lines.append(
            f"- 最后一次失败命令: {failure['command']}"
            + (f" (退出码 {code})" if code is not None else "")
        )
        if failure.get("signals"):
            lines.append("  失败项: " + "、".join(failure["signals"][:4]))
    if blocker:
        lines.append(f"- 当前阻塞点: {blocker}")
    block = "\n".join(lines) + "\n</结构化续接状态>"
    return block[:max_chars]


def get_structured_state_block(
    session_id: str, user_id: str = "default_user", exit_reason: str = "",
) -> str:
    """便捷入口：读账本 → 渲染。失败静默返回空串。"""
    try:
        from core.memory import conversation_ledger as cl
        entries = cl.session_entries(session_id, user_id)
        return build_structured_state_block(entries, exit_reason)
    except Exception:
        return ""
