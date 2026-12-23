# tests/regress/test_regress_ledger_full_fidelity.py
"""C1 / JSONL 单一真相源 — 全量保真回归守卫

收敛前 JSONL 账本 `append_entry` 把 canonical（user/assistant）硬截到
MAX_ENTRY_CHARS=2000，而 SQLite messages 存全量（65535）。同一对话两套口径
→ 任何读口翻到 JSONL 都拿不到完整答案。C1 把 JSONL 升级成全量真相源：

  - canonical（user/assistant/system/其它）不截断
  - tool 结果封顶 8000
  - llm_round 机器心跳保持 2000
  - 全量写入打 `"full": true` 标记；旧读端（session_entries/recent/search）
    忽略该字段，旧 2000 截断行照常可读（向后兼容）

治本目标: JSONL 不再是被截断的那套，五个读口都能信它。
"""
import json

import pytest

from core.memory import conversation_ledger as cl


@pytest.fixture
def ledger_root(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


# ── canonical 全量不截断 ──────────────────────────────────────────────

def test_full_user_untruncated_round_trip(ledger_root):
    long_user = "用" * 6000  # 远超 2000
    cl.append_entry("u", "s", "user", long_user, full=True)
    entries = cl.session_entries("s", "u")
    assert len(entries) == 1
    e = entries[0]
    assert e["role"] == "user"
    assert len(e["content"]) == 6000, "全量路径 canonical 不许截断"
    assert e.get("full") is True, "全量写入应带 full 标记"


def test_full_assistant_untruncated_round_trip(ledger_root):
    cl.append_entry("u", "s", "assistant", "答" * 12000, full=True)
    e = cl.session_entries("s", "u")[0]
    assert len(e["content"]) == 12000
    assert e.get("full") is True


# ── tool / llm_round 封顶 ─────────────────────────────────────────────

def test_full_tool_capped_8000(ledger_root):
    cl.append_entry("u", "s", "tool", "R" * 9000, full=True,
                    tool="execute_shell", tool_success=True, tool_args="cmd=x")
    e = cl.session_entries("s", "u")[0]
    assert len(e["content"]) == 8000, "tool 结果封顶 8000"
    assert e["tool"] == "execute_shell"
    assert e["tool_success"] is True
    assert e["tool_args"] == "cmd=x"


def test_full_llm_round_capped_2000(ledger_root):
    cl.append_entry("u", "s", "llm_round", "L" * 9000, full=True)
    e = cl.session_entries("s", "u")[0]
    assert len(e["content"]) == 2000, "llm_round 机器心跳保持 2000"


# ── 旧行为（full=False 默认）不动 ─────────────────────────────────────

def test_default_still_truncates_2000_no_marker(ledger_root):
    cl.append_entry("u", "s", "assistant", "A" * 5000)  # 默认 full=False
    e = cl.session_entries("s", "u")[0]
    assert len(e["content"]) == 2000, "默认路径保持 2000 截断"
    assert "full" not in e, "旧式行不该有 full 标记"


# ── 旧行向后兼容 ──────────────────────────────────────────────────────

def test_legacy_line_still_readable(ledger_root):
    """C1 之前落盘的 2000 截断行（无 full 键）仍能被 session_entries 读出。"""
    d = cl._ledger_dir("u")
    d.mkdir(parents=True, exist_ok=True)
    p = cl._month_file("u")
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "ts": "2026-01-01T00:00:00",
            "session_id": "s",
            "role": "user",
            "content": "legacy" * 1000,  # 模拟旧 2000 截断行
            "task": "t",
        }) + "\n")
    entries = cl.session_entries("s", "u")
    assert any(e.get("role") == "user" and "legacy" in e["content"]
               for e in entries)


def test_recent_and_search_ignore_full_marker(ledger_root):
    """全量行混在旧行里，recent/search 两个旧读端照常工作（忽略新字段）。"""
    cl.append_entry("u", "s", "user", "redis 太慢", full=True)
    cl.append_entry("u", "s", "assistant", "用 fastapi 重构查询接口", full=True)
    rec = cl.recent("u", limit=10)
    assert any(e["content"].startswith("redis") for e in rec)
    hits = cl.search("redis", "u")
    assert hits and hits[0]["role"] == "user"
