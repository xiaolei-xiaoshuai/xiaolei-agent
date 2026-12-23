"""守卫：CLI 导出/标题必须走 StandardSessionDB，杜绝复活死码 conversation_store。

根因: cli/export_dialog.py 曾 import 已废弃的 core/multi_agent_v2/agents/conversation_store.py
(ConversationStore.get_instance())，无会话时直接 ValueError("SQLite 中没有会话") 且缺表无 upsert 兜底；
cli/handlers/session_handler.py 的 title 逻辑重复引用同一死码。

修复:
- cli/export_dialog.py:61 起 export_from_store 改接 StandardSessionDB (显式 db_path, 导出文件名
  xiaolei_store_{sid[:8]}_{ts}.md, 标题取 task_description 或 meta.title)。
- cli/handlers/session_handler.py:228-247 title 块改 StandardSessionDB, :97 注释同步。
- 删除 core/multi_agent_v2/agents/conversation_store.py 死码。

双断言:
(1) 静态 — cli 两个文件对 ConversationStore/conversation_store 零命中;
(2) 行为 — tmp_path 显式 db_path 全流程: upsert(+meta title) → record_message → export_from_store
    产出 markdown, 标题/问答文本/角色分节齐全; 空库与缺失会话走显式 ValueError 路径。
"""

import re
from pathlib import Path

import pytest
from cli.export_dialog import export_from_store
from core.memory.session_db_standard import StandardSessionDB

REPO_ROOT = Path(__file__).resolve().parents[2]

_LEGACY_PATTERN = re.compile(r"ConversationStore|conversation_store")


def test_cli_export_files_have_no_legacy_conversation_store() -> None:
    targets = [
        REPO_ROOT / "cli" / "export_dialog.py",
        REPO_ROOT / "cli" / "handlers" / "session_handler.py",
    ]
    for path in targets:
        assert path.exists(), f"守卫目标文件缺失: {path}"
        text = path.read_text(encoding="utf-8")
        hits = _LEGACY_PATTERN.findall(text)
        assert hits == [], f"{path.name} 复活了死码 conversation_store 引用: {len(hits)} 处"


def test_export_from_store_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "guard_session.db"
    db = StandardSessionDB(str(db_path))
    db.upsert("test1", status="running", meta={"title": "守卫测试会话"})
    db.record_message("test1", "user", "守卫测试提问")
    db.record_message("test1", "assistant", "守卫测试回答")

    out_path = export_from_store(
        session_id="test1",
        output_dir=str(tmp_path / "exports"),
        db_path=str(db_path),
    )

    exported = Path(out_path)
    assert exported.exists()
    assert exported.name.startswith("xiaolei_store_test1")

    md = exported.read_text(encoding="utf-8")
    assert "对话导出" in md
    assert "守卫测试会话" in md
    assert "守卫测试提问" in md
    assert "守卫测试回答" in md
    assert "## 👤 USER (seq 1)" in md
    assert "## 🤖 ASSISTANT (seq 2)" in md


def test_export_from_store_missing_session_raises(tmp_path: Path) -> None:
    db_path = tmp_path / "guard_empty.db"
    StandardSessionDB(str(db_path))

    with pytest.raises(ValueError, match="会话不存在"):
        export_from_store(
            session_id="absent",
            output_dir=str(tmp_path / "exports"),
            db_path=str(db_path),
        )


def test_export_from_store_empty_db_raises(tmp_path: Path) -> None:
    db_path = tmp_path / "guard_void.db"
    StandardSessionDB(str(db_path))

    with pytest.raises(ValueError, match="SQLite 中没有会话"):
        export_from_store(
            session_id="",
            output_dir=str(tmp_path / "exports"),
            db_path=str(db_path),
        )
