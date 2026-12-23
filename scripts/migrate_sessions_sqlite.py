"""P0③: 迁移 ~/.xiaolei/sessions/ 到 SQLite + FTS5。

将 127 个 JSON 文件(消息流) + 12,276 个 session.md(元数据) 灌入
session_standard.db,新增 messages 表 + FTS5 全文索引。

用法:
    python scripts/migrate_sessions_sqlite.py            # 迁移(幂等,重复运行=去重)
    python scripts/migrate_sessions_sqlite.py --dry-run  # 预览不写入
    python scripts/migrate_sessions_sqlite.py --reset    # 清空 messages/FTS 后重跑
    python scripts/migrate_sessions_sqlite.py --search "关键词"  # FTS5 搜索示例
"""

import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(message)s")

SESSION_ROOT = Path(os.path.expanduser("~/.xiaolei/sessions"))
SESSION_DB_PATH = os.path.expanduser("~/.xiaolei/session_standard.db")

# ── Schema ────────────────────────────────────────────────────────────────

SCHEMA_UPGRADE_SQL = """
-- 已有 sessions 表(StandardSessionDB.acquire 创建,迁移时确保存在)
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    parent_id TEXT,
    status TEXT,
    lifecycle_flags TEXT,
    model_config TEXT,
    created_at TEXT,
    updated_at TEXT,
    meta_json TEXT
);

-- 消息表(按 session_id 组织,seq 保证顺序; UNIQUE 保证幂等)
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,               -- system/user/assistant/tool/system_summary
    content TEXT,
    tool_data TEXT,                   -- JSON: {tool_call_id, name, tool_success, tool_args}
    created_at TEXT,
    seq INTEGER NOT NULL,
    UNIQUE(session_id, seq) ON CONFLICT REPLACE,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_messages_role ON messages(role);

-- FTS5 全文索引(tokenize=unicode61; 中文需空格分词后 MATCH 生效)
CREATE VIRTUAL TABLE IF NOT EXISTS fts_messages USING fts5(
    session_id, role, content,
    content_rowid,
    tokenize='unicode61'
);

-- 触发器: INSERT 到 messages 时同步写入 fts_messages
CREATE TRIGGER IF NOT EXISTS trg_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO fts_messages(session_id, role, content, content_rowid)
    VALUES (NEW.session_id, NEW.role, NEW.content, NEW.id);
END;
CREATE TRIGGER IF NOT EXISTS trg_fts_delete AFTER DELETE ON messages BEGIN
    INSERT INTO fts_messages(fts_messages, rowid, session_id, role, content)
    VALUES ('delete', OLD.id, OLD.session_id, OLD.role, OLD.content);
END;
CREATE TRIGGER IF NOT EXISTS trg_fts_update AFTER UPDATE ON messages BEGIN
    INSERT INTO fts_messages(fts_messages, rowid, session_id, role, content)
    VALUES ('delete', OLD.id, OLD.session_id, OLD.role, OLD.content);
    INSERT INTO fts_messages(session_id, role, content, content_rowid)
    VALUES (NEW.session_id, NEW.role, NEW.content, NEW.id);
END;
"""


def _parse_session_md(md_path: Path) -> Optional[dict]:
    """解析 session.md 提取元数据。"""
    try:
        text = md_path.read_text(encoding="utf-8")
    except Exception:
        return None

    result = {}
    m = re.search(r"\*\*ID\*\*:\s*(\S+)", text)
    if m:
        result["id"] = m.group(1)
    m = re.search(r"\*\*Created\*\*:\s*(.+)", text)
    if m:
        result["created_at"] = m.group(1).strip()
    m = re.search(r"\*\*Task\*\*:\s*(.+)", text)
    if m:
        result["task"] = m.group(1).strip()
    # Summary (JSON array, 可能跨行)
    m = re.search(r"## Summary\s*\n```json\s*\n(.*?)```", text, re.DOTALL)
    if not m:
        m = re.search(r"## Summary\s*\n(\[[^\]]*\])", text, re.DOTALL)
    if m:
        try:
            result["summary"] = json.loads(m.group(1))
        except json.JSONDecodeError:
            result["summary"] = m.group(1)
    return result


def _load_json_messages(json_path: Path) -> list:
    """读取一个 session JSON 文件的消息数组。解析失败返回空列表。"""
    try:
        d = json.loads(json_path.read_text(encoding="utf-8"))
        if isinstance(d, list):
            return d
    except Exception:
        pass
    return []


def _cjk_space(text: str) -> str:
    """在 CJK 字符间插入空格,使 FTS5 unicode61 能分词中文。

    unicode61 将连续 CJK 视为一个不可分词的 token;加空格后每个字成为独立 token,
    MATCH '助手' 等价于 MATCH '助 手'(短语匹配)。
    """
    return re.sub(r'([\u4e00-\u9fff\uff00-\uffef])', r' \1 ', text)


def _extract_tool_data(msg: dict) -> Optional[str]:
    """从消息提取工具相关数据为 JSON 字符串。"""
    tool_keys = [k for k in ("tool_call_id", "name", "tool", "tool_success", "tool_args") if k in msg]
    if tool_keys:
        data = {k: msg[k] for k in tool_keys}
        return json.dumps(data, ensure_ascii=False)
    return None


def migrate(db_path: str, root: Path, dry_run: bool = False, reset: bool = False):
    """执行迁移(幂等)。

    Args:
        db_path: SQLite 数据库路径
        root: ~/.xiaolei/sessions 目录
        dry_run: 仅预览 schema 不写入
        reset: 清空 messages/FTS 表后重跑
    """
    t0 = time.time()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # ── 初始化 schema ──
    if reset:
        logger.info("🔄 RESET: 清空 messages/FTS...")
        cur.execute("DROP TABLE IF EXISTS fts_messages")
        cur.execute("DROP TABLE IF EXISTS messages")
        conn.commit()

    cur.executescript(SCHEMA_UPGRADE_SQL)
    conn.commit()

    # ── 统计源数据 ──
    json_files = sorted([f for f in root.glob("*.json") if f.is_file()])
    md_dirs = sorted([d for d in root.iterdir() if d.is_dir() and (d / "session.md").exists()])

    logger.info(f"📊 源数据: {len(json_files)} JSON 文件, {len(md_dirs)} session.md 目录")
    if dry_run:
        logger.info("🏁 DRY RUN — 仅生成 schema,不写入数据")
        conn.close()
        return

    # ── 灌入 messages (JSON 文件) ──
    msg_inserted = 0
    tool_inserted = 0
    error_files = 0
    for jf in json_files:
        sid = jf.stem
        msgs = _load_json_messages(jf)
        if not msgs:
            error_files += 1
            continue
        # Upsert session 元数据
        cur.execute(
            "INSERT OR IGNORE INTO sessions(id, status, created_at, lifecycle_flags, meta_json) VALUES(?,?,?,?,?)",
            (sid, "complete", None, None, json.dumps({"source": "json_session", "file": jf.name})),
        )
        for i, msg in enumerate(msgs):
            role = msg.get("role", "unknown")
            content = msg.get("content", "") or ""
            tool_data = _extract_tool_data(msg)
            # 标记压缩/摘要类型
            compact_meta = msg.get("compact_metadata") or msg.get("is_compact_summary")
            if compact_meta and role == "system":
                role = "system_summary"
            cur.execute(
                "INSERT INTO messages(session_id, role, content, tool_data, created_at, seq) VALUES(?,?,?,?,?,?)",
                (sid, role, _cjk_space(content), tool_data, None, i),
            )
            msg_inserted += 1
            if role == "tool" or tool_data:
                tool_inserted += 1
        conn.commit()

    # ── 灌入 session.md 元数据 (目录型 sessions) ──
    md_upserted = 0
    for md_dir in md_dirs:
        sid = md_dir.name
        meta = _parse_session_md(md_dir / "session.md")
        if not meta or "id" not in meta:
            continue
        created = meta.get("created_at")
        task = meta.get("task", "")
        summary = json.dumps(meta.get("summary", []), ensure_ascii=False) if meta.get("summary") else None
        cur.execute("SELECT id FROM sessions WHERE id=?", (sid,))
        existing = cur.fetchone()
        if existing is None:
            cur.execute(
                "INSERT INTO sessions(id, status, created_at, lifecycle_flags, meta_json) VALUES(?,?,?,?,?)",
                (sid, "complete", created, json.dumps({"task": task, "source": "session_md"}),
                 json.dumps({"task": task, "summary": summary})),
            )
        else:
            cur.execute("SELECT meta_json FROM sessions WHERE id=?", (sid,))
            row = cur.fetchone()
            existing_meta = json.loads(row[0] if row and row[0] else "{}")
            if task and not existing_meta.get("task"):
                existing_meta["task"] = task
            if summary and not existing_meta.get("summary"):
                existing_meta["summary"] = summary
            cur.execute("UPDATE sessions SET meta_json=? WHERE id=?", (json.dumps(existing_meta), sid))
        md_upserted += 1
    conn.commit()

    # ── 重建 FTS 索引(确保一致性) ──
    logger.info("🔄 重建 FTS5 索引...")
    # Drop+recreate FTS 虚拟表(DELETE + 触发器会导致 delete 标记残留)
    cur.execute("DROP TABLE IF EXISTS fts_messages")
    # 重新创建(触发器已重新绑定,后续 messages INSERT 自动同步)
    cur.executescript(SCHEMA_UPGRADE_SQL)
    conn.commit()
    # 重新灌入所有消息(触发器自动同步 fts_messages; UNIQUE 去重)
    for jf in json_files:
        sid = jf.stem
        msgs = _load_json_messages(jf)
        if not msgs:
            continue
        for i, msg in enumerate(msgs):
            role = msg.get("role", "unknown")
            content = msg.get("content", "") or ""
            tool_data = _extract_tool_data(msg)
            compact_meta = msg.get("compact_metadata") or msg.get("is_compact_summary")
            if compact_meta and role == "system":
                role = "system_summary"
            cur.execute(
                "INSERT OR REPLACE INTO messages(session_id, role, content, tool_data, created_at, seq) "
                "VALUES(?,?,?,?,?,?)",
                (sid, role, content, tool_data, None, i),
            )
    conn.commit()

    # ── 验证 ──
    total_msgs = cur.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    total_sessions = cur.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    fts_count = cur.execute("SELECT COUNT(*) FROM fts_messages").fetchone()[0]
    elapsed = time.time() - t0

    logger.info(f"\n✅ 迁移完成!")
    logger.info(f"   消息: {total_msgs:,} 条 (含 {tool_inserted:,} 条工具调用)")
    logger.info(f"   会话: {total_sessions:,} 个 (md 解析 {md_upserted:,} 个)")
    logger.info(f"   FTS5: {fts_count:,} 条索引")
    logger.info(f"   耗时: {elapsed:.1f}s")
    logger.info(f"   JSON 解析错误: {error_files} 个文件")

    conn.close()


def search(db_path: str, query: str, limit: int = 10) -> list[dict]:
    """FTS5 全文搜索(英文 MATCH + 中文 LIKE 回退)。返回 dict 列表。"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row  # 按列名访问
    cur = conn.cursor()
    # 中文查询用 LIKE(FTS5 unicode61 不直接支持中文短语匹配);
    # 英文/混合用 FTS5 MATCH
    if re.search(r'[\u4e00-\u9fff]', query):
        rows = cur.execute(
            "SELECT m.session_id, m.role, m.content AS snippet, 0 AS rank "
            "FROM messages m WHERE m.content LIKE ? LIMIT ?",
            (f'%{query}%', limit),
        ).fetchall()
    else:
        rows = cur.execute(
            "SELECT session_id, role, snippet(fts_messages, -1, '**', '**', '...', 15) AS snippet, rank "
            "FROM fts_messages WHERE fts_messages MATCH ? ORDER BY rank LIMIT ?",
            (query, limit),
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]  # type: ignore[arg-type]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="P0③: 迁移 sessions 到 SQLite+FTS5")
    parser.add_argument("--dry-run", action="store_true", help="预览不写入")
    parser.add_argument("--reset", action="store_true", help="清空后重跑")
    parser.add_argument("--search", type=str, help="FTS5 搜索示例")
    parser.add_argument("--db", default=SESSION_DB_PATH, help="SQLite 路径")
    args = parser.parse_args()

    if args.search:
        results = search(args.db, args.search)
        for r in results:
            print(f"[{r['session_id']}] {r['role']}: {r['snippet']}")
    else:
        migrate(args.db, SESSION_ROOT, dry_run=args.dry_run, reset=args.reset)
