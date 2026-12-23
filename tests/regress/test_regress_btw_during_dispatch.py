"""回归守卫: /btw P1 — 执行态插话 + ledger 备注 + task_continuation 过滤 (2026-11-17).

P1 红线:
  1. btw 面板在 dispatch task 存活时仍可开 (显示层叠加, 不阻塞主任务)。
  2. XIAOLEI_BTW_LEDGER=1 时 Q/A 以 meta.btw 备注进 ledger (默认关不落账)。
  3. task_continuation 的 <任务接续> 块与续接消息流 过滤 meta.btw 条目
     (插话备注不污染跨会话续接快照)。
"""
import os
import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_HANDLER = _REPO / "cli" / "handlers" / "btw_handler.py"
_LEDGER = _REPO / "core" / "memory" / "conversation_ledger.py"
_CONT = _REPO / "core" / "memory" / "task_continuation.py"


class TestLedgerMetaSupport:
    def test_append_entry_accepts_meta(self):
        src = _LEDGER.read_text(encoding="utf-8")
        assert "meta: Optional[Dict[str, Any]] = None" in src, "append_entry 应有 meta 参数"
        assert 'entry["meta"]' in src, "meta 应落 JSONL 条目"

    def test_recent_supports_exclude_btw(self):
        src = _LEDGER.read_text(encoding="utf-8")
        assert "exclude_btw" in src, "recent() 应支持 exclude_btw 参数"
        assert '(e.get("meta") or {}).get("btw")' in src, "应按 meta.btw 过滤"


class TestLedgerNoteDefaultOff:
    """默认不落账, XIAOLEI_BTW_LEDGER=1 才写。"""

    def test_maybe_ledger_note_exists(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert "def _maybe_ledger_note" in src

    def test_gated_by_env(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert 'os.environ.get("XIAOLEI_BTW_LEDGER")' in src, "应以 env 门控 (默认关)"

    def test_writes_with_btw_meta(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert 'meta={"btw": True}' in src, "备注应打 meta.btw=True 标记"

    def test_both_paths_call_note(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert src.count("_maybe_ledger_note(cli, q, answer)") >= 2, "TUI 与非 TUI 两路径都应落备注"


class TestTaskContinuationFiltersBtw:
    """续接块 + 续接消息流 都过滤 meta.btw 条目。"""

    def test_block_builder_filters(self):
        src = _CONT.read_text(encoding="utf-8")
        assert src.count('if not ((e.get("meta") or {}).get("btw"))') >= 2, (
            "task_continuation 两处 session_entries 调用都应过滤 btw 备注"
        )

    def test_messages_from_ledger_filters(self):
        src = _CONT.read_text(encoding="utf-8")
        m = re.search(
            r"def _messages_from_ledger.*?if not \(\(e\.get\(\"meta\"\) or \{\}\)\.get\(\"btw\"\)\)",
            src, re.S)
        assert m, "_messages_from_ledger 应过滤 meta.btw"
