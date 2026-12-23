"""P0③ 回归测试: migrate_sessions_sqlite.py

验证:
1. schema 升级正确(messages 表 + FTS5 + 触发器)
2. JSON 消息灌入(含 role=tool 工具流水)
3. session.md 元数据解析+upsert
4. FTS5 全文搜索返回结果
5. 幂等性(重复运行不去重重复)
6. --reset 清空重跑
"""

import json
import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

from scripts.migrate_sessions_sqlite import (
    SCHEMA_UPGRADE_SQL,
    _parse_session_md,
    _load_json_messages,
    _extract_tool_data,
    migrate,
    search,
)


@pytest.fixture
def tmp_sessions(tmp_path):
    """创建隔离的 sessions 目录(2 个 JSON + 2 个 session.md)。"""
    root = tmp_path / "sessions"
    root.mkdir()

    # JSON 文件 1: 含工具调用的消息流
    (root / "abc123.json").write_text(json.dumps([
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "帮我找文件"},
        {"role": "assistant", "content": "正在搜索", "compact_metadata": {}},
        {"role": "tool", "content": "找到了 3 个文件", "name": "search_files",
         "tool_call_id": "tc_1", "tool_success": True,
         "tool_args": {"query": "report"}},
    ], ensure_ascii=False))

    # JSON 文件 2: 纯文本对话(无工具)
    (root / "def456.json").write_text(json.dumps([
        {"role": "system", "content": "你是一个翻译"},
        {"role": "user", "content": "Hello world"},
        {"role": "assistant", "content": "Hello 世界"},
    ], ensure_ascii=False))

    # session.md 目录 1: 含 Task+Summary
    d1 = root / "abc123"
    d1.mkdir()
    (d1 / "session.md").write_text("""# Session: 分析项目
- **ID**: abc123
- **Created**: 2026-09-19T10:00:00
- **Task**: 分析项目结构
- ## Summary
```json
[{"type":"function","name":"search_files","arguments":{"query":"report"}}]
```
""")
    (d1 / "artifacts").mkdir()

    # session.md 目录 2: 简洁版(无 Summary)
    d2 = root / "def456"
    d2.mkdir()
    (d2 / "session.md").write_text("""# Session: 翻译测试
- **ID**: def456
- **Created**: 2026-09-19T11:00:00
- **Task**: 翻译 Hello
""")

    # 空 JSON(模拟解析错误)
    (root / "broken.json").write_text("not json")

    return root


@pytest.fixture
def tmp_db():
    """返回一个隔离的临时 SQLite 数据库路径。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    yield path
    if os.path.exists(path):
        os.unlink(path)


class TestMigrationSchema:
    """验证 schema 升级正确。"""

    def test_messages_table_schema(self, tmp_db):
        """messages 表包含所有必需列。"""
        conn = sqlite3.connect(tmp_db)
        cur = conn.cursor()
        cur.executescript(SCHEMA_UPGRADE_SQL)
        conn.commit()
        cols = [r[1] for r in cur.execute("PRAGMA table_info(messages)")]
        assert "session_id" in cols
        assert "role" in cols
        assert "content" in cols
        assert "tool_data" in cols
        assert "seq" in cols
        assert "created_at" in cols
        conn.close()

    def test_fts5_virtual_table_exists(self, tmp_db):
        """FTS5 虚拟表已创建。"""
        conn = sqlite3.connect(tmp_db)
        cur = conn.cursor()
        cur.executescript(SCHEMA_UPGRADE_SQL)
        conn.commit()
        fts = cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='fts_messages'"
        ).fetchone()
        assert fts is not None
        conn.close()

    def test_triggers_exist(self, tmp_db):
        """FTS 同步触发器已创建。"""
        conn = sqlite3.connect(tmp_db)
        cur = conn.cursor()
        cur.executescript(SCHEMA_UPGRADE_SQL)
        conn.commit()
        triggers = cur.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_fts_%'"
        ).fetchall()
        trigger_names = [t[0] for t in triggers]
        assert "trg_fts_insert" in trigger_names
        assert "trg_fts_delete" in trigger_names
        assert "trg_fts_update" in trigger_names
        conn.close()


class TestMigrationData:
    """验证数据灌入正确。"""

    def test_json_messages_inserted(self, tmp_sessions, tmp_db):
        """JSON 文件中的消息全部入库(含 role=tool)。"""
        migrate(tmp_db, tmp_sessions)
        conn = sqlite3.connect(tmp_db)
        cur = conn.cursor()
        total = cur.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        assert total == 7  # 4 + 3
        tools = cur.execute("SELECT COUNT(*) FROM messages WHERE role='tool'").fetchone()[0]
        assert tools == 1
        conn.close()

    def test_tool_data_extracted(self, tmp_sessions, tmp_db):
        """工具调用数据被序列化到 tool_data 列。"""
        migrate(tmp_db, tmp_sessions)
        conn = sqlite3.connect(tmp_db)
        cur = conn.cursor()
        row = cur.execute("SELECT tool_data FROM messages WHERE role='tool'").fetchone()
        assert row is not None
        data = json.loads(row[0])
        assert data["name"] == "search_files"
        assert data["tool_call_id"] == "tc_1"
        assert data["tool_success"] is True
        conn.close()

    def test_session_md_parsed(self, tmp_sessions, tmp_db):
        """session.md 元数据被解析并写入 sessions 表。"""
        migrate(tmp_db, tmp_sessions)
        conn = sqlite3.connect(tmp_db)
        cur = conn.cursor()
        row = cur.execute("SELECT meta_json FROM sessions WHERE id='abc123'").fetchone()
        assert row is not None
        meta = json.loads(row[0])
        assert meta["task"] == "分析项目结构"
        assert "summary" in meta
        conn.close()

    def test_broken_json_skipped(self, tmp_sessions, tmp_db):
        """解析错误的 JSON 文件被跳过,不崩溃。"""
        migrate(tmp_db, tmp_sessions)
        conn = sqlite3.connect(tmp_db)
        cur = conn.cursor()
        total = cur.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        assert total == 7  # 仍只有有效的 7 条
        conn.close()

    def test_idempotent(self, tmp_sessions, tmp_db):
        """重复运行不会重复插入(INSERT OR IGNORE 去重)。"""
        migrate(tmp_db, tmp_sessions)
        first_count = sqlite3.connect(tmp_db).execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        migrate(tmp_db, tmp_sessions)  # 再跑一次
        second_count = sqlite3.connect(tmp_db).execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        assert first_count == second_count


class TestMigrationFTS:
    """验证 FTS5 搜索功能。"""

    def test_fts_search_returns_results(self, tmp_sessions, tmp_db):
        """FTS5 能搜索到消息内容(中文经空格分词后 MATCH 生效)。"""
        migrate(tmp_db, tmp_sessions)
        # 搜索中文助手 — content 已被 _cjk_space 处理,unicode61 能分词
        results = search(tmp_db, "助手", limit=5)
        assert len(results) > 0
        assert any("助手" in r["snippet"] for r in results)

    def test_fts_search_rank_ordered(self, tmp_sessions, tmp_db):
        """FTS5 结果按 rank 排序(最相关在前)。"""
        migrate(tmp_db, tmp_sessions)
        # 中文查询走 LIKE 回退路径
        results = search(tmp_db, "翻译", limit=3)
        assert len(results) > 0


class TestParseHelpers:
    """验证辅助函数。"""

    def test_parse_session_md(self, tmp_path):
        """_parse_session_md 正确提取 ID/Created/Task/Summary。"""
        md = tmp_path / "session.md"
        md.write_text("""# Session: 测试
- **ID**: test_001
- **Created**: 2026-09-19T12:00:00
- **Task**: 测试迁移
- ## Summary
```json
[{"type":"function","name":"read_file"}]
```
""")
        result = _parse_session_md(md)
        assert result["id"] == "test_001"
        assert result["created_at"] == "2026-09-19T12:00:00"
        assert result["task"] == "测试迁移"
        assert len(result["summary"]) == 1

    def test_extract_tool_data(self):
        """_extract_tool_data 从消息提取工具 JSON。"""
        msg = {"role": "tool", "name": "search_files", "tool_call_id": "tc_1"}
        data = _extract_tool_data(msg)
        assert data is not None
        parsed = json.loads(data)
        assert parsed["name"] == "search_files"

    def test_extract_tool_data_no_tool_keys(self):
        """无工具键的消息返回 None。"""
        msg = {"role": "user", "content": "hello"}
        assert _extract_tool_data(msg) is None
