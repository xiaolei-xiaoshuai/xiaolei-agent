# tests/regress/test_regress_switch_jsonl_first.py
"""C2 / JSONL 单一真相源 — /switch 接收口 JSONL-first 回归守卫

收敛前 `/switch` 读口只读 SQLite（session_handler:915 load_thread_messages）。
C2 把接收口翻成 JSONL-first：`load_session_view` 先读 JSONL 全量事件流，
该会话账本空（老会话 / 未 backfill）才回落 SQLite 兜底。

守卫直接打 `load_session_view`（纯函数，零 IO 依赖），验证：
  ① 新会话走 JSONL（拿到 user/assistant 全量清洗后的对话）
  ② 无 JSONL 的老会话返回 []（调用方据此落 SQLite 兜底，行为不回退）
  ③ 清洗口径：tool/system/llm_round 行剔除、assistant 双胞胎去重、
     LLM_MOCK / JSON dump 残片丢弃（镜像 load_thread_messages._convert）
  ④ tail 语义：只留最近 limit 条
  ⑤ 无 full 标记的旧行照样读进（向后兼容）
"""
import pytest

from core.memory import conversation_ledger as cl
from core.conversation_threads import load_session_view


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", r)
    return r


def test_new_session_jsonl_first(root):
    cl.append_entry("u", "s", "user", "写个快排", full=True)
    cl.append_entry("u", "s", "assistant", "好的，这是快排实现…", full=True)
    view = load_session_view("s", 200, "u")
    assert [m["role"] for m in view] == ["user", "assistant"]
    assert view[0]["content"] == "写个快排"
    assert view[1]["content"].startswith("好的")


def test_empty_session_returns_empty_for_sqlite_fallback(root):
    # 该会话账本空 → 返回 []，/switch 调用方据 falsy 回落 SQLite
    assert load_session_view("nope", 200, "u") == []


def test_tool_system_llm_round_rows_excluded(root):
    cl.append_entry("u", "s", "user", "q", full=True)
    cl.append_entry("u", "s", "tool", "R" * 9000, full=True,
                    tool="execute_shell", tool_success=True, tool_args="cmd=x")
    cl.append_entry("u", "s", "system", "交付验收通过", full=True,
                    tool="quality_gate", tool_success=True)
    cl.append_entry("u", "s", "llm_round", '{"phase":"done"}', full=True)
    cl.append_entry("u", "s", "assistant", "a", full=True)
    view = load_session_view("s", 200, "u")
    assert [m["role"] for m in view] == ["user", "assistant"]


def test_assistant_twin_and_mock_deduped(root):
    cl.append_entry("u", "s", "user", "q", full=True)
    cl.append_entry("u", "s", "assistant", "same", full=True)
    cl.append_entry("u", "s", "assistant", "same", full=True)      # 双胞胎
    cl.append_entry("u", "s", "assistant", "[LLM_MOCK] 兜底", full=True)  # 占位丢弃
    cl.append_entry("u", "s", "assistant", "final", full=True)
    view = load_session_view("s", 200, "u")
    contents = [m["content"] for m in view if m["role"] == "assistant"]
    assert contents == ["same", "final"]


def test_tail_limit_keeps_recent(root):
    for i in range(30):
        cl.append_entry("u", "s", "user", f"q{i}", full=True)
    view = load_session_view("s", 10, "u")
    assert len(view) == 10
    assert view[0]["content"] == "q20"     # 最近 10 条 = q20..q29
    assert view[-1]["content"] == "q29"


def test_legacy_unflagged_entries_still_loaded(root):
    # 无 full 标记的旧式行（默认 2000 截断）也读进 JSONL 视图
    cl.append_entry("u", "s", "user", "old line")
    view = load_session_view("s", 200, "u")
    assert any(m["content"] == "old line" for m in view)
