"""web_app/tools.py — 网页版 agent 的安全工具集 (OpenAI tools schema + 执行器)

设计 (penguin 精髓: 工具可换, 引擎不含细节):
  - 每个工具 = 一个 OpenAI function schema + 一个纯执行函数
  - 危险工具 (write_file / run_shell) 需审批 (server 端接门)
  - 路径一律限定在 PROJECT_ROOT 内, 防越界
"""
from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

# 网页版 agent 的工作根目录 — 默认 = 小雷版 agent 项目根, 可用 env 覆盖
PROJECT_ROOT = Path(os.getenv("WEB_AGENT_ROOT", os.getcwd())).resolve()


def _confine(rel: str) -> Path:
    """把相对/绝对路径收进 PROJECT_ROOT, 越界则抛错。"""
    p = (PROJECT_ROOT / rel).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
    if not str(p).startswith(str(PROJECT_ROOT)):
        raise PermissionError(f"路径越出工作根: {rel}")
    return p


def read_file(path: str) -> str:
    p = _confine(path)
    if not p.exists():
        return f"[错误] 文件不存在: {path}"
    try:
        return p.read_text(encoding="utf-8")[:20000]
    except Exception as e:  # noqa: BLE001
        return f"[错误] 读取失败: {e}"


def list_files(path: str = ".") -> str:
    p = _confine(path)
    if not p.is_dir():
        return f"[错误] 不是目录: {path}"
    lines = []
    for entry in sorted(p.iterdir()):
        if entry.name.startswith(".") and entry.name in {".git", "node_modules", "__pycache__"}:
            continue
        lines.append(("📁 " if entry.is_dir() else "   ") + entry.name)
    return "\n".join(lines[:500]) or "(空目录)"


def write_file(path: str, content: str) -> str:
    """需要审批。"""
    p = _confine(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"已写入 {path} ({len(content)} 字符)"


def run_shell(command: str, timeout: int = 30) -> str:
    """需要审批。在项目根目录跑 shell, 有超时。"""
    timeout = max(1, min(int(timeout or 30), 120))
    try:
        r = subprocess.run(
            command, shell=True, cwd=str(PROJECT_ROOT),
            capture_output=True, text=True, timeout=timeout,
        )
        out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.stderr else "")
        return f"[exit={r.returncode}]\n" + (out[:8000] or "(无输出)")
    except subprocess.TimeoutExpired:
        return f"[超时] 命令 {timeout}s 未完成: {command}"
    except Exception as e:  # noqa: BLE001
        return f"[错误] {e}"


# 需人工审批的工具名
APPROVAL_TOOLS = {"write_file", "run_shell"}

# OpenAI function-calling schema
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取工作目录内的文本文件内容 (前 20000 字符)。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "相对工作根的路径"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出目录下的文件与子目录。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "目录路径, 默认当前目录"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入/覆盖文件 (需要用户审批)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "在工作目录执行 shell 命令 (需要用户审批, 有超时)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "description": "超时秒数, 默认 30"},
                },
                "required": ["command"],
            },
        },
    },
]

_TOOL_FN = {
    "read_file": lambda a: read_file(a["path"]),
    "list_files": lambda a: list_files(a.get("path", ".")),
    "write_file": lambda a: write_file(a["path"], a["content"]),
    "run_shell": lambda a: run_shell(a.get("command", ""), a.get("timeout", 30)),
}


def needs_approval(name: str) -> bool:
    return name in APPROVAL_TOOLS


def execute_tool(name: str, args: dict) -> str:
    """执行工具, 永远返回字符串 (不抛到上层, 错误也作为结果给模型看)。"""
    fn = _TOOL_FN.get(name)
    if fn is None:
        return f"[错误] 未知工具: {name}"
    try:
        return str(fn(args or {}))
    except Exception as e:  # noqa: BLE001
        return f"[错误] {type(e).__name__}: {e}"
