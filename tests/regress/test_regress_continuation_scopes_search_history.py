"""回归: 续接任务里 `search_history` 不许把模型带回到别的未完成任务（2026-10-26 遗留项 2）。

现场:
    `-c` 续接的任务串里有 "上次" 字样, 提示词规则要求"上次+名词 → 先调
    search_history"。于是模型去翻全量账本, 翻到**另一个**没做完的任务的旧记录,
    跟着旧线索跑了 —— 续接块明明在, 却被历史锚点盖过。

修法 (软 + 硬):
  1. 软: `prompts/system/base.txt` + `prompts/tools/search_history.txt` 加例外 ——
     任务里已有 `<任务接续>` 块时以块为准, 不要翻账本"复核";
  2. 硬: `_handle_search_history` 认出续接会话 →
     `recent` 未显式指定 session_id 时默认只看本会话; `search` 结果前加作用域提示。
"""
import asyncio
import types

from core.memory import task_continuation as tc
from core.memory import conversation_ledger


def _call(args, ctx):
    """`_handle_search_history` 是 async 的, 测试里同步驱动。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_search_history
    return asyncio.run(_handle_search_history(args, ctx))

CONT_TASK = """继续上次未完成任务

<任务接续> 上一次会话未完成任务（<会话即状态> 续接，不是从头重做）。
会话 id: eeee4444（全文: ~/.xiaolei/sessions/eeee4444.json）
原任务: 把上次算出的那个数字加 1
硬约束: 先 read_file 核对上述 durable state（会话记录/spill）…</任务接续>"""

PLAIN_TASK = "把上次算出的那个数字加 1，写进 out.md"


class TestContinuationSessionId:
    def test_extracts_id_from_block(self):
        assert tc.continuation_session_id(CONT_TASK) == "eeee4444"

    def test_plain_task_has_no_scope(self):
        assert tc.continuation_session_id(PLAIN_TASK) == ""

    def test_block_without_session_line_is_empty(self):
        assert tc.continuation_session_id("<任务接续> 没写会话 id </任务接续>") == ""


class TestRecentDefaultsToContinuedSession:
    def test_recent_scoped_to_continuation_session(self, monkeypatch):
        seen = {}

        def fake_recent(user_id, limit=20, session_id=""):
            seen["sid"] = session_id
            return []

        monkeypatch.setattr(conversation_ledger, "recent", fake_recent)
        ctx = types.SimpleNamespace(task_description=CONT_TASK, user_id="u1")
        r = _call({"action": "recent"}, ctx)
        assert r.get("ok") is True
        assert seen["sid"] == "eeee4444", "续接时 recent 默认必须只看本会话"

    def test_explicit_session_id_wins(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(
            conversation_ledger, "recent",
            lambda user_id, limit=20, session_id="": seen.setdefault("sid", session_id) or [])
        ctx = types.SimpleNamespace(task_description=CONT_TASK, user_id="u1")
        _call({"action": "recent", "session_id": "other1"}, ctx)
        assert seen["sid"] == "other1", "调用方显式指定时不能被续接覆盖"

    def test_plain_task_keeps_global_scope(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(
            conversation_ledger, "recent",
            lambda user_id, limit=20, session_id="": seen.setdefault("sid", session_id) or [])
        ctx = types.SimpleNamespace(task_description=PLAIN_TASK, user_id="u1")
        _call({"action": "recent"}, ctx)
        assert seen["sid"] == "", "非续接任务保持原有全局口径"


class TestSearchResultCarriesScopeHint:
    def test_continuation_search_is_annotated(self, monkeypatch):
        monkeypatch.setattr(conversation_ledger, "search_or_fallback",
                            lambda *a, **k: [])
        monkeypatch.setattr(conversation_ledger, "format_hits",
                            lambda hits, **k: "[命中] 另一个任务的旧记录")
        ctx = types.SimpleNamespace(task_description=CONT_TASK, user_id="u1")
        r = _call({"action": "search", "query": "报告"}, ctx)
        assert "以 <任务接续> 块为准" in str(r.get("data")), (
            "续接时翻账本必须提示：别被别的任务带跑"
        )

    def test_plain_search_has_no_extra_hint(self, monkeypatch):
        monkeypatch.setattr(conversation_ledger, "search_or_fallback",
                            lambda *a, **k: [])
        monkeypatch.setattr(conversation_ledger, "format_hits",
                            lambda hits, **k: "[命中] 正常结果")
        ctx = types.SimpleNamespace(task_description=PLAIN_TASK, user_id="u1")
        r = _call({"action": "search", "query": "报告"}, ctx)
        assert "以 <任务接续> 块为准" not in str(r.get("data"))


class TestPromptsStateTheException:
    def test_base_prompt_has_continuation_exception(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        base = (root / "prompts/system/base.txt").read_text(encoding="utf-8")
        assert "<任务接续>" in base, "base 提示词必须写明续接块优先"

    def test_tool_prompt_has_continuation_exception(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        txt = (root / "prompts/tools/search_history.txt").read_text(encoding="utf-8")
        assert "<任务接续>" in txt

    def test_continuation_block_carries_the_constraint(self):
        block = tc.build_continuation_context
        src = (__import__("pathlib").Path(tc.__file__).read_text(encoding="utf-8"))
        assert "不要用 search_history 去翻别的会话" in src, (
            "续接块自身也要带约束 (提示词被裁剪时仍生效)"
        )
        assert callable(block)
