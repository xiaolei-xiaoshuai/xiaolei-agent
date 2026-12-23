"""P0 完整会话落盘回归: 收尾时落一份 complete.md (2026-10-18 体检 P0)

根因: 会话"结果"分散在 5 层存储 (session.md/conversation_log/final_answer/
  SQLite/JSONL 账本), 翻"当时完整聊了啥"拼不全 — 缺一份人读完整会话档案。

修复位置: core/memory/complete_session.py
  build_complete_session(user_id, session_id, task, final_answer, exit_reason)
  纯函数: 从 JSONL 账本 (conversation_ledger.recent) 取本会话条目 + 账本
  原始行, 组装 "用户原话 / 工具流水 / 最终回答 / 涉及文件 / 退出原因" 一份
  markdown。零 LLM (确定性), 账本取不到时退化为仅用 task+final_answer (不抛)。
  coordinator.finalize 在主代理路径调它 → session_manager.record_artifact
  ("complete", ...) 落到 artifacts/complete.md, 异常不阻塞收尾。

守卫目标 (hermetic, 不碰 ~/.xiaolei / 外网 / 真 LLM):
  1) 有账本条目时 complete.md 含用户原话 + 工具流水 + 最终回答 + 退出原因
  2) 账本空时退化为 task+final_answer (不抛, 不脑补)
  3) 涉及文件从账本 tool_args 路径提取 (复用 conversation_summary._extract_paths)
  4) finalize 主代理路径接线: 落 complete 档案, 异常吞掉不阻塞 (静态源码守卫)
"""
import json
import os
from pathlib import Path

from core.memory import complete_session as cs


def _make_ledger(tmp_path, entries):
    """造一份 JSONL 账本文件, 指向 conversation_ledger.HISTORY_ROOT。"""
    import core.memory.conversation_ledger as cl
    root = tmp_path / "history"
    user_dir = root / "u_test"
    user_dir.mkdir(parents=True)
    fp = user_dir / "2026-10.jsonl"
    with open(fp, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    return cl, root


_ENTRIES = [
    {"ts": "1", "session_id": "s1", "role": "user",
     "content": "去 GitHub 找流行的 AI agent 框架，生成报告", "task": "T"},
    {"ts": "2", "session_id": "s1", "role": "assistant",
     "content": "我先查一下", "task": ""},
    {"ts": "3", "session_id": "s1", "role": "tool",
     "content": "got 15 items", "task": "", "tool": "fetch_url",
     "tool_success": True, "tool_args": "url=https://api.github.com/search"},
    {"ts": "4", "session_id": "s1", "role": "tool",
     "content": "written", "task": "", "tool": "write_file",
     "tool_success": True, "tool_args": "path=/tmp/report.md content=ok"},
]


class TestBuildCompleteSession:
    def test_contains_user_text_tool_stream_answer_exit(self, tmp_path, monkeypatch):
        cl, _ = _make_ledger(tmp_path, _ENTRIES)
        monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
        out = cs.build_complete_session(
            "u_test", "s1", "去 GitHub 找流行的 AI agent 框架，生成报告",
            "报告已生成在 /tmp/report.md", exit_reason="deliverable_complete")
        # 用户原话
        assert "去 GitHub 找流行的 AI agent 框架" in out, "用户原话必须在"
        # 工具流水
        assert "fetch_url" in out and "write_file" in out, "工具流水必须在"
        # 最终回答
        assert "/tmp/report.md" in out, "最终回答必须在"
        # 退出原因
        assert "deliverable_complete" in out, "退出原因必须在"
        # 标题
        assert "完整会话" in out or "Complete" in out

    def test_empty_ledger_degrades_no_raise(self, tmp_path, monkeypatch):
        """账本取不到条目 → 退化为仅用 task + final_answer, 不抛不脑补。"""
        import core.memory.conversation_ledger as cl
        monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "no_such_dir")
        out = cs.build_complete_session(
            "u_test", "s1", "分析项目", "分析完成, 共 3 个模块", exit_reason="completed_with_answer")
        assert "分析项目" in out
        assert "分析完成, 共 3 个模块" in out
        assert "completed_with_answer" in out

    def test_relevant_files_extracted_from_tool_args(self, tmp_path, monkeypatch):
        cl, _ = _make_ledger(tmp_path, _ENTRIES)
        monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
        out = cs.build_complete_session(
            "u_test", "s1", "T", "done", exit_reason="completed_with_answer")
        assert "/tmp/report.md" in out, "write_file 的 tool_args 路径应进 涉及文件"

    def test_dedup_consecutive_assistant(self, tmp_path, monkeypatch):
        """账本把同一最终回答重复落账 → complete.md 不复读。"""
        dup = _ENTRIES + [
            {"ts": "5", "session_id": "s1", "role": "assistant", "content": "报告已生成", "task": ""},
            {"ts": "6", "session_id": "s1", "role": "assistant", "content": "报告已生成", "task": ""},
        ]
        cl, _ = _make_ledger(tmp_path, dup)
        monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
        out = cs.build_complete_session("u_test", "s1", "T", "报告已生成", exit_reason="x")
        # 最终回答段只出现一次
        assert out.count("报告已生成") <= 2, "重复落账不得复读"


class TestFinalizeWiring:
    """coordinator.finalize 主代理路径接线: 落 complete 档案 + 异常不阻塞。

    静态源码守卫 (对齐 tests/regress/test_regress_p0_conv_summary_structured_fields.py
    的纯函数断言风格): 确认 finalize 调用了 build_complete_session 且包在
    try/except 里 (不阻塞收尾)。
    """

    def test_finalize_calls_build_complete_session(self):
        import inspect
        import core.memory.coordinator as coord
        src = inspect.getsource(coord.MemoryCoordinator.finalize)
        assert "record_complete_session" in src, "finalize 必须调用 record_complete_session"

    def test_finalize_wiring_wrapped_in_try_except(self):
        """接线点必须有 try/except — 任何异常不得阻塞会话收尾。"""
        import inspect
        import core.memory.coordinator as coord
        src = inspect.getsource(coord.MemoryCoordinator.finalize)
        # record_complete_session 调用点附近必须有 except
        idx = src.find("record_complete_session")
        tail = src[idx:idx + 2000]
        assert "except" in tail, "complete 落盘必须 try/except 包裹, 异常不阻塞收尾"
