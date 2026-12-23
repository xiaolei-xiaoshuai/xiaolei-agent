"""回归守卫: 续接回放的消息来源要能兜底（账本 JSONL → SQLite → 旧 JSON 壳）。

## 为什么 (2026-10-27)

`_session_messages()` 只读 `sessions/<sid>.json`, 而那个文件**只在主循环正常
结束后写一次**（`_save_history`）。中断 → 文件不存在 → 续接块里没有上次的
对话, 模型只能从头重做。

会话库（SQLite messages）是每步实时写的, 中断也有 —— 必须当成主源兜底。
另外 `tool_data` 是 dict, 需映射成 `tool_calls` 才能被 `_one_line()` 显示。

## 语义迁移 (C3 / 记忆收敛 2026-11)

拍板「JSONL 为唯一真相源」后，来源顺序翻成 **账本(JSONL) → SQLite → 旧 JSON 壳**：
账本全量且 append-only（C1），比 shell（只在正常收尾写一次）更全，故升为主源。
本文件随之迁移（未删测试）：
  - `test_json_present_wins` → `test_sqlite_beats_shell_when_ledger_empty`
    （账本空时 SQLite 优先于 shell；shell 降为最后兜底）
  - `test_ledger_is_last_resort` → `test_ledger_is_primary_source`
    （账本有数据时优先于 SQLite）
"""

import json

from core.memory import task_continuation as tc
from core.memory.session_db_standard import StandardSessionDB

SID = "msg00001"


def _seed_msgs() -> None:
    db = StandardSessionDB()
    db.upsert(SID, status="interrupted", meta={"task": "搜索百度热搜并写报告"})
    db.record_message(SID, "user", "搜索百度热搜, 并在桌面生成分析报告")
    db.record_message(
        SID, "tool", "【百度热搜】东鹏饮料终止与姆巴佩合作 …",
        tool_data={"name": "web_search", "arguments": {"query": "百度热搜榜"}},
    )


class TestSessionMessagesFallback:
    def test_json_missing_falls_back_to_sqlite(self):
        _seed_msgs()
        msgs = tc._session_messages(SID)
        assert len(msgs) == 2
        assert msgs[0]["role"] == "user"
        assert "百度热搜" in msgs[0]["content"]

    def test_empty_shell_falls_back_to_sqlite(self, monkeypatch):
        # C3 迁移: 旧 test_empty_json_falls_back_to_sqlite —— shell 是空 JSON 时
        # 照样回落（新顺序: 账本空 → SQLite → shell）
        _seed_msgs()
        p = tc._sessions_dir() / f"{SID}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(tc, "_messages_from_ledger", lambda *a, **k: [])
        assert len(tc._session_messages(SID)) == 2

    def test_sqlite_beats_shell_when_ledger_empty(self, monkeypatch):
        # C3 迁移: 旧 test_json_present_wins（shell 优先）已废 —— 顺序翻成
        # 账本 → SQLite → shell。账本空时 SQLite 优先于 shell。
        _seed_msgs()
        p = tc._sessions_dir() / f"{SID}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps([{"role": "assistant", "content": "来自旧 JSON"}],
                                ensure_ascii=False), encoding="utf-8")
        # 隔离: 账本对该 sid 无条目
        monkeypatch.setattr(tc, "_messages_from_ledger", lambda *a, **k: [])
        msgs = tc._session_messages(SID)
        assert len(msgs) == 2, "账本空时应回落到 SQLite（2 条），不再是 shell"
        assert any("百度热搜" in m["content"] for m in msgs)
        assert not any(m["content"] == "来自旧 JSON" for m in msgs)

    def test_shell_is_last_fallback(self, monkeypatch):
        # 账本 + SQLite 都空时，旧 JSON 壳是最后兜底
        p = tc._sessions_dir() / f"{SID}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps([{"role": "assistant", "content": "来自旧 JSON"}],
                                ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(tc, "_messages_from_ledger", lambda *a, **k: [])
        monkeypatch.setattr(tc, "_messages_from_db", lambda *a, **k: [])
        msgs = tc._session_messages(SID)
        assert len(msgs) == 1 and msgs[0]["content"] == "来自旧 JSON"

    def test_ledger_is_primary_source(self, monkeypatch):
        # C3 迁移: 旧 test_ledger_is_last_resort（账本是最后兜底）已废 ——
        # 账本是单一真相源，优先于 SQLite。
        _seed_msgs()
        monkeypatch.setattr(
            tc, "_messages_from_ledger",
            lambda *a, **k: [{"role": "user", "content": "账本主源", "tool_calls": []}],
        )
        msgs = tc._session_messages(SID)
        assert msgs and msgs[0]["content"] == "账本主源", "账本有数据时必须优先于 SQLite"

    def test_tool_data_maps_to_tool_calls(self, monkeypatch):
        _seed_msgs()
        monkeypatch.setattr(tc, "_messages_from_ledger", lambda *a, **k: [])
        msgs = tc._session_messages(SID)
        tool_msg = [m for m in msgs if m["role"] == "tool"][0]
        assert tool_msg["tool_calls"], "tool_data 必须映射成 tool_calls, 否则回放里看不到工具"
        assert tool_msg["tool_calls"][0]["function"]["name"] == "web_search"


class TestTranscriptBlock:
    def test_build_transcript_block_uses_sqlite(self):
        _seed_msgs()
        block = tc.build_transcript_block(SID)
        assert f"会话={SID}" in block
        assert "条数=2" in block
        assert "百度热搜" in block, "回放必须带上次的真实内容"

    def test_empty_when_nothing_anywhere(self):
        assert tc.build_transcript_block("ghost999") == ""
