"""回归守卫: `/switch` 历史回灌 —— 只灌"人话" + 取**最近** N 条 + 轮数口径。

来源: 2026-10-19 评审 `/switch`(跨 C 线对话切换) 时发现的 3 个预存缺陷, 已修:

- **P1 历史回灌掺进原始流水行**: `load_thread_messages` 原先原样返回 `messages`
  表**全部**行。而 `record_message` 是在 **LLM 原始响应层**落账的
  (`{"choices":[{"message":...}]}` JSON dump / 只有 `tool_calls` 的空文本 /
  `[LLM_MOCK] ...` 占位), 另有 role='tool' 的执行流水行 —— 切回旧对话线等于把
  "自己说过一段 JSON" 喂回模型。
  实测生产库: assistant 行 8395 条里 **2621 条**以 `{`/`[` 开头 (干净结果行只有 17 条)。
- **P2 `limit` 取的是最早 N 条**: 原先要取最近 N 条得调用方自己 count+offset,
  而 `handle_switch` 没做 → 长会话切回来只看到陈年开头。
- **P3 "N 条消息"是混合量纲**: `count_messages` 数全部行 (含每次工具调用一条的
  tool 行), 显示 12 条其实可能只有 1 轮。

对应实现: `core/conversation_threads.py` (`_extract_history_text` /
`load_thread_messages(tail=..., sanitize=...)` / `ConversationThread.turn_count`)、
`core/memory/session_db_standard.py::count_turns`、
`cli/handlers/session_handler.py` (两处加载点传 `tail=True` + 显示"轮/行")。
"""

import json

import pytest

from core.conversation_threads import (
    ConversationThreadManager,
    load_thread_messages,
)
from core.memory.session_db_standard import StandardSessionDB


def _choices(content: str = "", with_tool_call: bool = False) -> str:
    """造一行 record_message 风格的"LLM 原始响应" dump"""
    message = {"role": "assistant", "content": content}
    if with_tool_call:
        message["tool_calls"] = [{"id": "call_1", "type": "function"}]
    return json.dumps({"choices": [{"message": message}]}, ensure_ascii=False)


@pytest.fixture
def mgr(tmp_path):
    """hermetic: DB 落在 tmp_path, 绝不碰 ~/.xiaolei"""
    db = StandardSessionDB(db_path=str(tmp_path / "session_standard.db"))
    return ConversationThreadManager(db=db)


# ── P1: 只灌"人话" ────────────────────────────────────────────────────────────

def test_raw_llm_choices_dump_not_reloaded_as_history(mgr):
    """`{"choices":[...]}` 原始 dump 不能当 assistant 历史 (能抽出文本就抽)"""
    db = mgr._db
    t = mgr.create_thread(name="脏数据")
    db.record_message(t.thread_id, "user", "帮我查天气")
    db.record_message(t.thread_id, "assistant", _choices("", with_tool_call=True))
    db.record_message(t.thread_id, "assistant", _choices("今天晴，25 度"))

    msgs = load_thread_messages(t.thread_id, db=db)

    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["content"] == "帮我查天气"
    # 只有 tool_calls、没有文本的那行被丢掉; 有文本的被**抽出来**
    assert msgs[1]["content"] == "今天晴，25 度"
    assert "choices" not in msgs[1]["content"]


def test_tool_rows_not_reloaded(mgr):
    """role='tool' 的执行流水行不是对话历史 (chat_history 只认 user/assistant)"""
    db = mgr._db
    t = mgr.create_thread(name="工具流水")
    db.record_message(t.thread_id, "user", "读一下 README")
    for i in range(5):
        db.record_message(t.thread_id, "tool", f"read_file → chunk {i}")
    db.record_message(t.thread_id, "assistant", "README 讲的是安装步骤")

    msgs = load_thread_messages(t.thread_id, db=db)

    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert all("chunk" not in m["content"] for m in msgs)


def test_llm_mock_placeholder_not_reloaded(mgr):
    """`[LLM_MOCK]` 兜底占位不是模型说过的话"""
    db = mgr._db
    t = mgr.create_thread(name="占位")
    db.record_message(t.thread_id, "user", "你好")
    db.record_message(t.thread_id, "assistant", "[LLM_MOCK] 系统正在处理您的请求...")
    db.record_message(t.thread_id, "assistant", "你好，有什么可以帮你？")

    msgs = load_thread_messages(t.thread_id, db=db)

    assert [m["content"] for m in msgs] == ["你好", "你好，有什么可以帮你？"]


def test_plain_bracket_text_kept(mgr):
    """以 `[` 开头但解析不出 dump 的正常句子要保住 (宁可少灌也不能灌错/灌丢)"""
    db = mgr._db
    t = mgr.create_thread(name="方括号")
    db.record_message(t.thread_id, "assistant", "[重要] 先说结论")

    msgs = load_thread_messages(t.thread_id, db=db)

    assert [m["content"] for m in msgs] == ["[重要] 先说结论"]


def test_raw_and_result_row_deduped(mgr):
    """同一段文本既有流水行又有结果行 (双轨) → 只回灌一条"""
    db = mgr._db
    t = mgr.create_thread(name="双轨")
    db.record_message(t.thread_id, "user", "总结一下")
    db.record_message(t.thread_id, "assistant", _choices("已完成总结"))
    db.record_result(t.thread_id, "已完成总结", model="test-model")

    msgs = load_thread_messages(t.thread_id, db=db)

    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[-1]["content"] == "已完成总结"


def test_sanitize_false_keeps_raw_rows(mgr):
    """sanitize=False 时退回原语义 (给排查用, 别在正常链路开)"""
    db = mgr._db
    t = mgr.create_thread(name="诊断")
    db.record_message(t.thread_id, "tool", "raw tool row")

    raw = load_thread_messages(t.thread_id, db=db, sanitize=False)
    clean = load_thread_messages(t.thread_id, db=db)

    assert len(raw) == 1 and raw[0]["role"] == "tool"
    assert clean == []


# ── P2: 取最近 N 条 ───────────────────────────────────────────────────────────

def test_tail_takes_most_recent_not_earliest(mgr):
    """tail=True → 最近 N 条 (长会话切回来要看的是"刚聊到哪")"""
    db = mgr._db
    t = mgr.create_thread(name="长会话")
    for i in range(250):
        db.record_message(t.thread_id, "user", f"第{i}轮")

    msgs = load_thread_messages(t.thread_id, limit=10, db=db, tail=True)

    assert [m["content"] for m in msgs] == [f"第{i}轮" for i in range(240, 250)]


def test_default_keeps_earliest_semantics(mgr):
    """tail 默认 False → 保持"最早 N 条"旧语义 (旧调用方/旧测试不回退)"""
    db = mgr._db
    t = mgr.create_thread(name="兼容")
    for i in range(5):
        db.record_message(t.thread_id, "user", f"消息{i}")

    msgs = load_thread_messages(t.thread_id, limit=2, db=db)

    assert [m["content"] for m in msgs] == ["消息0", "消息1"]


def test_tail_pages_past_dirty_tail(mgr):
    """尾部堆满 tool 流水 / JSON dump 时, tail 要能继续往前翻, 而不是切到空"""
    db = mgr._db
    t = mgr.create_thread(name="脏尾巴")
    db.record_message(t.thread_id, "user", "开头这轮")
    for i in range(300):
        db.record_message(t.thread_id, "tool", f"tool chunk {i}")
        db.record_message(t.thread_id, "assistant", _choices("", with_tool_call=True))

    msgs = load_thread_messages(t.thread_id, limit=5, db=db, tail=True)

    # 翻过 600 行脏流水, 还是能把唯一一条人话翻出来
    assert [m["content"] for m in msgs] == ["开头这轮"]


# ── P3: 轮数口径 ──────────────────────────────────────────────────────────────

def test_count_turns_ignores_tool_rows(mgr):
    """轮数只数 user 行: 1 轮 = 1 次用户输入, 与工具调用次数无关"""
    db = mgr._db
    t = mgr.create_thread(name="口径")
    db.record_message(t.thread_id, "user", "第一个问题")
    for i in range(9):
        db.record_message(t.thread_id, "tool", f"tool {i}")
    db.record_message(t.thread_id, "assistant", "答完了")
    db.record_message(t.thread_id, "user", "第二个问题")

    assert db.count_turns(t.thread_id) == 2      # 2 轮
    assert db.count_messages(t.thread_id) == 12  # 12 行 (把 9 条工具流水也数进去)


def test_list_threads_reports_turn_and_row_counts(mgr):
    """/switch --list 显示的是"轮/行", 且是**现查**的 (不吃 meta 里的陈旧值)"""
    db = mgr._db
    t = mgr.create_thread(name="列表")
    db.record_message(t.thread_id, "user", "问题")
    db.record_message(t.thread_id, "tool", "流水")
    db.record_message(t.thread_id, "assistant", "回答")

    listed = [x for x in mgr.list_threads() if x.thread_id == t.thread_id][0]

    assert listed.turn_count == 1
    assert listed.message_count == 3


def test_switch_to_refreshes_turn_count(mgr):
    """切换时刷新 turn_count (与 message_count 同一处刷新)"""
    db = mgr._db
    t = mgr.create_thread(name="切换刷新")
    for _ in range(3):
        db.record_message(t.thread_id, "user", "问")
        db.record_message(t.thread_id, "tool", "流水")

    switched = mgr.switch_to(t.thread_id, load_history=True)

    assert switched.turn_count == 3
    assert switched.message_count == 6


# ── 端到端: handler 层真的把干净且最近的历史灌进 chat_history ────────────────

def test_handle_switch_loads_clean_recent_history(mgr, capsys):
    """/switch <id> → chat_history 里只有"人话"、且是最近的, 不是 JSON dump / 老开头"""
    from unittest.mock import MagicMock
    from cli.handlers.session_handler import SessionHandler
    from cli.command_parser import ParsedCommand

    db = mgr._db
    t = mgr.create_thread(name="端到端")
    # 前 250 轮: 每轮一条 user + 一堆脏流水
    for i in range(250):
        db.record_message(t.thread_id, "user", f"第{i}轮")
        db.record_message(t.thread_id, "tool", f"tool chunk {i}")
        db.record_message(t.thread_id, "assistant", _choices("", with_tool_call=True))
    # 最后一轮: 一句完整的人话回答
    db.record_message(t.thread_id, "user", "最后一问")
    db.record_message(t.thread_id, "assistant", _choices("最后一答"))

    cli = MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.thread_manager = mgr

    parsed = ParsedCommand()
    parsed.command_type = None
    parsed.action = t.thread_id
    parsed.params = {}
    SessionHandler(cli).handle_switch(parsed)

    hist = cli.chat_history
    assert hist, "历史不能是空的 (脏尾巴不能把 tail 切空)"
    assert cli.session_id == t.thread_id
    assert all(m["role"] in ("user", "assistant") for m in hist)
    assert not any("choices" in m["content"] for m in hist)
    # 最近的一条一定是最后那轮问答, 而不是第 0 轮
    assert hist[-1]["content"] == "最后一答"
    assert hist[-2]["content"] == "最后一问"
    assert all("第0轮" != m["content"] for m in hist)
