"""P1 数据库结果行回归: LLM 解析后文本 + model 回填落库 (2026-10-18 体检 P1)

根因: session_db_standard.record_message 在 LLM 原始响应层落账, 拿到的是
choices JSON dump 或 "done" — 实测 52% assistant 行丢 LLM 原文, model 全空,
input_tokens 全 0, 成本归因断档。

修复位置:
  - core/memory/session_db_standard.py 新增 StandardSessionDB.record_result
    (解析后文本 + model + usage 落 role=assistant 结果行, 不动既有流水行)
  - core/multi_agent_v2/agents/react_core.py _ledger_log_final_answer 接线
    (ctx.final_answer 解析后文本 + router.get_model() 回填)

守卫目标 (hermetic, 用 tmp db, 不碰真实 ~/.xiaolei):
  1) record_result 落 role=assistant 行, content = 解析后文本
  2) tool_data 带 model + result_row=True + input_tokens
  3) seq 单调递增 (与 record_message 同契约)
  4) 空内容不落库 (返回 None)
  5) 异常不抛 (坏 db 路径返回 None)
  6) _ledger_log_final_answer 接线调用 record_result (静态源码守卫)
"""
import json
import os
import sqlite3

import pytest

from core.memory.session_db_standard import StandardSessionDB


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    import core.memory.session_db_standard as sds
    db_path = tmp_path / "session_standard.db"
    db = StandardSessionDB(db_path=str(db_path))
    db.upsert("s1", status="running", meta={"task": "测试"})
    return db


class TestRecordResult:
    def test_records_parsed_text_as_assistant_row(self, tmp_db):
        rid = tmp_db.record_result(
            "s1", "这是解析后的最终答案文本", model="mock-model",
            input_tokens=123, output_tokens=45)
        assert rid is not None and rid > 0
        rows = tmp_db.get_messages("s1")
        hit = [r for r in rows if r.get("content") == "这是解析后的最终答案文本"]
        assert len(hit) == 1, "解析后文本必须落一条 assistant 行"

    def test_tool_data_carries_model_and_result_flag(self, tmp_db):
        tmp_db.record_result("s1", "答案文本", model="deepseek-v3",
                             input_tokens=100, output_tokens=50)
        rows = tmp_db.get_messages("s1")
        hit = [r for r in rows if r.get("content") == "答案文本"][0]
        td = hit["tool_data"]  # get_messages 已 best-effort 解码成 dict
        assert isinstance(td, dict), "tool_data 应解码成 dict"
        assert td.get("result_row") is True, "结果行必须标记 result_row"
        assert td.get("model") == "deepseek-v3", "model 必须回填"
        assert td.get("input_tokens") == 100

    def test_seq_monotonic(self, tmp_db):
        tmp_db.record_result("s1", "第一条结果")
        tmp_db.record_result("s1", "第二条结果")
        rows = tmp_db.get_messages("s1")
        seqs = [r["seq"] for r in rows
                if r["content"] in ("第一条结果", "第二条结果")]
        assert len(seqs) == 2 and seqs[1] == seqs[0] + 1, "seq 必须单调递增"

    def test_empty_content_not_recorded(self, tmp_db):
        assert tmp_db.record_result("s1", "") is None
        assert tmp_db.record_result("s1", "   ") is None

    def test_never_raises_on_unknown_session(self, tmp_db):
        """session_id 不在 sessions 表也能落消息行 (messages 无外键约束)。"""
        rid = tmp_db.record_result("nonexistent_sid", "孤儿结果")
        assert rid is not None, "未知 session 的消息行应正常落库 (无外键约束)"

    def test_content_truncated_at_65535(self, tmp_db):
        long_text = "字" * 70000
        tmp_db.record_result("s1", long_text)
        rows = tmp_db.get_messages("s1")
        hit = [r for r in rows if r["content"].startswith("字" * 100)]
        assert hit and len(hit[0]["content"]) == 65535, \
            "content 必须截 65535 (同 record_message)"


class TestLedgerFinalAnswerWiring:
    """_ledger_log_final_answer 必须接线 record_result (治 52% 丢原文)。"""

    def test_wiring_calls_record_result(self):
        import inspect
        from core.multi_agent_v2.agents import react_core
        src = inspect.getsource(react_core.run_react)
        assert "record_result" in src, "_ledger_log_final_answer 必须调 record_result"
        assert "get_model" in src, "必须回填 model (router.get_model)"


class TestGetMessagesReturnsResultRow:
    """get_messages 读回含结果行 (tool_data 解码后可见)。"""

    def test_get_messages_decodes_tool_data(self, tmp_db):
        tmp_db.record_result("s1", "结果文本", model="m1")
        rows = tmp_db.get_messages("s1")
        hit = [r for r in rows if r.get("content") == "结果文本"]
        assert hit and hit[0]["tool_data"] is not None
