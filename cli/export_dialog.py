"""对话导出 — /export 命令或独立脚本"""

import json
import os
from datetime import datetime


def export_session(session_id: str, chat_history: list, task: str = "",
                   output_dir: str = "~/Desktop") -> str:
    """导出当前会话为 Markdown 文件

    Args:
        session_id: 会话 ID
        chat_history: [{"role": "user"/"assistant", "content": str}]
        task: 当前任务描述
        output_dir: 输出目录

    Returns:
        导出的文件路径
    """
    output_dir = os.path.expanduser(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"xiaolei_dialog_{session_id}_{ts}.md"
    path = os.path.join(output_dir, filename)

    lines = [
        f"# XiaoLei AI Agent — 对话导出",
        f"",
        f"- **会话 ID**: `{session_id}`",
        f"- **任务**: {task or '(无)'}",
        f"- **消息数**: {len(chat_history)}",
        f"- **导出时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"",
        f"---",
        f"",
    ]

    for i, msg in enumerate(chat_history):
        role = msg.get("role", "")
        content = msg.get("content", "")

        if role == "user":
            lines.append(f"## 👤 用户")
        elif role == "assistant":
            lines.append(f"## 🤖 Agent")
        else:
            lines.append(f"## ❓ {role}")

        lines.append("")
        lines.append(content)
        lines.append("")

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return path


def export_from_store(session_id: str = "",
                      output_dir: str = "~/Desktop",
                      db_path: str = "") -> str:
    """导出 StandardSessionDB 会话为 Markdown (空 session_id=最新会话)"""
    from core.memory.session_db_standard import StandardSessionDB

    if db_path:
        db_file = os.path.expanduser(db_path)
        os.makedirs(os.path.dirname(db_file), exist_ok=True)
        db = StandardSessionDB(db_file)
    else:
        db = StandardSessionDB()

    if not session_id:
        sessions = db.list(include_archived=True)
        if not sessions:
            raise ValueError("SQLite 中没有会话")
        session_id = sessions[0]["id"]

    row = db.get_session_row(session_id)
    if not row:
        raise ValueError(f"会话不存在: {session_id}")

    task_description = row.get("task_description") or ""
    meta = {}
    try:
        meta = json.loads(row.get("meta_json") or "{}")
    except Exception:
        meta = {}
    title = meta.get("title", "") or task_description

    total = 0
    msgs = []
    if not db_path:
        # C8: JSONL-first（默认库）— 账本条目洗成 SQLite 行形状；老会话
        # （零账本条目）落 SQLite 兜底。显式 db_path = 纯 SQLite 归档路径，
        # 不参与（它指向自定义库，账本对不上）。
        from core.memory.conversation_ledger import (
            count_session_entries_any_user, session_rows_any_user)
        total = count_session_entries_any_user(session_id)
        if total:
            msgs = session_rows_any_user(session_id, limit=total, offset=0)
    if not total:
        total = db.count_messages(session_id)
        if total > 0:
            msgs = db.get_messages(session_id, limit=total, offset=0)

    output_dir = os.path.expanduser(output_dir)
    os.makedirs(output_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(output_dir, f"xiaolei_store_{session_id[:8]}_{ts}.md")

    lines = [
        f"# XiaoLei Agent — 对话导出 (JSONL 账本, 老会话 SQLite 兜底)",
        f"",
        f"- **会话 ID**: `{session_id}`",
        f"- **标题/任务**: {title or '(无)'}",
        f"- **消息数**: {total}",
        f"- **导出时间**: {datetime.now().isoformat()}",
        f"",
        f"---",
        f"",
    ]

    role_icons = {"user": "👤", "assistant": "🤖", "system": "⚙️"}

    for msg in msgs:
        role = str(msg.get("role", ""))
        icon = role_icons.get(role, "❓")
        seq = msg.get("seq", "")
        content = msg.get("content") or ""
        lines.append(f"## {icon} {role.upper()} (seq {seq})")
        lines.append("")
        lines.append(content[:5000])
        lines.append("")

        tool_data = msg.get("tool_data")
        tools = []
        if isinstance(tool_data, str):
            try:
                tool_data = json.loads(tool_data)
            except Exception:
                tool_data = None
        if isinstance(tool_data, list):
            tools = tool_data
        elif isinstance(tool_data, dict):
            tools = [tool_data]
        for td in tools:
            if not isinstance(td, dict):
                continue
            icon = "✅" if td.get("success") else "❌"
            lines.append(f"- {icon} **{td.get('name')}**")
        if tools:
            lines.append("")

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return path
