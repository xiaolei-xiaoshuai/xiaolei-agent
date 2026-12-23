import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.memory.history_index import HistoryIndex


def test_index_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        hi = HistoryIndex(data_dir=d)
        hi.append_messages("s1", [
            {"role": "user", "text": "帮我写个爬虫"},
            {"role": "assistant", "text": "好的，已生成 crawler.py"},
        ])
        hi.append_messages("s1", [
            {"role": "user", "text": "再加个测试"},
            {"role": "assistant", "text": "完成，test_crawler.py 已添加"},
        ])

        doc = hi.load_session("s1")
        assert doc["updated"] > 0
        assert len(doc["messages"]) == 4

        hits = hi.search("爬虫")
        assert hits, "keyword search should find messages"
        assert any("爬虫" in h["text"] for h in hits)
        eng = hi.search("crawler")
        assert eng and any("crawler" in h["text"].lower() for h in eng)

        user_hits = hi.search("测试", role="user")
        assert user_hits and all(h["role"] == "user" for h in user_hits)

        recent = hi.recent(limit=5)
        assert recent and recent[0]["sid"] == "s1"

        stats = hi.stats()
        assert stats["session_count"] == 1
        assert stats["total_messages"] == 4

        # index persisted on disk
        with open(os.path.join(d, "index.json"), "r", encoding="utf-8") as f:
            idx = json.load(f)
        assert idx["sessions"][0]["sid"] == "s1"


def test_missing_session_safe():
    with tempfile.TemporaryDirectory() as d:
        hi = HistoryIndex(data_dir=d)
        doc = hi.load_session("nope")
        assert doc["messages"] == []
        assert hi.search("anything") == []


def test_and_semantics():
    with tempfile.TemporaryDirectory() as d:
        hi = HistoryIndex(data_dir=d)
        hi.append_messages("a", [{"role": "user", "text": "项目 优化 建议"}])
        assert hi.search("项目 优化")
        assert not hi.search("项目 不存在")


if __name__ == "__main__":
    test_index_roundtrip()
    test_missing_session_safe()
    test_and_semantics()
    print("history_index tests passed")
