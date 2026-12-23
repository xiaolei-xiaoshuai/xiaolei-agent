"""回归守卫: JSONL 会话恢复 — "切回这个对话时把它弄回来" 的完整链路.

背景 (2026-11-16): 月 JSONL 账本 (conversation_ledger) 只按 user 混排全部门户,
没有"按会话拎出 + 整份回放"的入口; 切换对话时只能靠 LLM 自己翻文件。
本轮补:
  - conversation_ledger.session_entries / export_session_jsonl
  - task_continuation.restore_session (JSONL 事件流 + run_state 耐久状态)
守卫钉死: 会话过滤不串门 / 跨月拼接 / 独立 JSONL 可解析 / 恢复块含工具标签与
耐久三件套 / 空 sid 与不存在会话返回空串 (不阻塞主流程)。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.memory import conversation_ledger as cl
from core.memory import task_continuation as tc


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    """把账本根指到 tmp, 并预置跨月的两个会话."""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    d = root / "default_user"
    d.mkdir(parents=True)
    # 2026-09.jsonl: 会话 A 的两条 (一条带工具元数据) + 会话 B 一条
    with open(d / "2026-09.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": "2026-09-01T10:00:00", "session_id": "sid-A",
                            "role": "user", "content": "把排序脚本写完", "task": ""},
                           ensure_ascii=False) + "\n")
        f.write(json.dumps({"ts": "2026-09-01T10:05:00", "session_id": "sid-A",
                            "role": "tool", "content": "written /tmp/sort.py",
                            "task": "", "tool": "write_file",
                            "tool_success": True, "tool_args": "path=/tmp/sort.py"},
                           ensure_ascii=False) + "\n")
        f.write(json.dumps({"ts": "2026-09-02T09:00:00", "session_id": "sid-B",
                            "role": "user", "content": "另一件事", "task": ""},
                           ensure_ascii=False) + "\n")
    # 2026-10.jsonl: 会话 A 又续了一条 (跨月)
    with open(d / "2026-10.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": "2026-10-01T11:00:00", "session_id": "sid-A",
                            "role": "assistant", "content": "排序脚本已交付",
                            "task": ""}, ensure_ascii=False) + "\n")
    return root


def test_session_entries_filters_and_spans_months(ledger_env):
    entries = cl.session_entries("sid-A", "default_user")
    assert len(entries) == 3                    # 跨 9 月 + 10 月两条都拿到
    assert {e["role"] for e in entries} == {"user", "tool", "assistant"}
    assert all(e["session_id"] == "sid-A" for e in entries)
    tool = [e for e in entries if e["role"] == "tool"][0]
    assert tool["tool"] == "write_file"         # 工具元数据不丢


def test_session_entries_no_cross_session_leak(ledger_env):
    assert cl.session_entries("sid-B", "default_user") and \
        all(e["session_id"] == "sid-B" for e in cl.session_entries("sid-B", "default_user"))
    assert cl.session_entries("sid-X", "default_user") == []


def test_session_entries_newest_first(ledger_env):
    entries = cl.session_entries("sid-A", "default_user", newest_first=True)
    assert entries[0]["ts"] == "2026-10-01T11:00:00"


def test_export_session_jsonl_writes_parseable_file(ledger_env, tmp_path):
    out = tmp_path / "export" / "sid-A.jsonl"
    stat = cl.export_session_jsonl("sid-A", "default_user", str(out))
    assert stat["entries"] == 3 and out.exists()
    lines = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    assert [l["ts"] for l in lines] == [
        "2026-09-01T10:00:00", "2026-09-01T10:05:00", "2026-10-01T11:00:00"]


def test_restore_session_empty_sid_returns_empty(ledger_env):
    assert tc.restore_session("") == ""
    assert tc.restore_session(None) == ""


def test_restore_session_includes_event_stream_and_tool_tags(ledger_env, monkeypatch):
    from core.memory import run_state as rs
    monkeypatch.setattr(rs, "is_run_dir", lambda sid: False)   # 无 run 目录
    block = tc.restore_session("sid-A", "default_user")
    assert "<恢复会话 sid-A 账本事件流 条数=3>" in block
    assert "[工具:write_file]" in block                        # 工具流水带标签
    assert "把排序脚本写完" in block
    assert "排序脚本已交付" in block
    # 会话全貌按时间顺序
    assert block.index("2026-09-01T10:00:00") < block.index("2026-10-01T11:00:00")


def test_restore_session_includes_run_state_files(ledger_env, tmp_path, monkeypatch):
    """run_state 耐久状态 (task.md/notes.md/evidence.md) 并入恢复块."""
    from core.memory import run_state as rs
    rdir = tmp_path / "runs" / "sid-A"
    rdir.mkdir(parents=True)
    (rdir / "task.md").write_text("原任务: 排序脚本", encoding="utf-8")
    (rdir / "notes.md").write_text("- 轮次: 3\n", encoding="utf-8")
    monkeypatch.setattr(rs, "is_run_dir", lambda sid: True)
    monkeypatch.setattr(rs, "run_dir", lambda sid: rdir)
    block = tc.restore_session("sid-A", "default_user")
    assert "<恢复会话 sid-A 耐久状态>" in block
    assert "### task.md" in block and "排序脚本" in block
    assert "### notes.md" in block
    assert "### evidence.md" not in block      # 没写的文件不硬塞


def test_restore_session_unknown_returns_empty(ledger_env, monkeypatch):
    from core.memory import run_state as rs
    monkeypatch.setattr(rs, "is_run_dir", lambda sid: False)
    assert tc.restore_session("no-such-sid", "default_user") == ""
