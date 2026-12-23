# tests/regress/test_regress_ledger_tool_trace.py
"""账本 role=tool 工具流水落账 回归守卫

问题(V2 审计 4B.1): history 账本 21124 行里 role 只有 user/assistant,
工具执行流水 0 条 → 跨会话续做时"之前做了什么"完全找不到
(实证: 9-18 分析 deepseek-harness 任务 2h49m, 账本里只有 4 行 user/assistant)。

修复(对标 Hermes 软归档可追溯):
- append_entry 支持 role="tool" 时带 tool / tool_success / tool_args 元数据
- react_core on_tool_invoke 工具结果落 ctx.tool_results 后,
  主 agent(非子代理)调 _ledger_log_module(role="tool") 把
  [关键参数 → ✅/❌ 结果摘要] 写进账本
治本: 翻账本能看到执行过程, 不只是问与答。
"""

import json

from core.memory.conversation_ledger import append_entry


class TestLedgerToolTrace:
    def test_tool_role_writes_metadata(self, tmp_path, monkeypatch):
        """role=tool 条目带 tool/tool_success/tool_args 字段"""
        root = tmp_path / "history"
        monkeypatch.setattr(
            "core.memory.conversation_ledger.HISTORY_ROOT", root
        )
        append_entry(
            "u1", "s1", "tool",
            "[command=ls → ✅ total 2",
            task="分析项目",
            tool="execute_shell",
            tool_success=True,
            tool_args="command=ls",
        )
        files = list(root.glob("u1/*.jsonl"))
        assert len(files) == 1, "账本应落盘到 user 目录月文件"
        entry = json.loads(files[0].read_text().strip().splitlines()[-1])
        assert entry["role"] == "tool"
        assert entry["tool"] == "execute_shell"
        assert entry["tool_success"] is True
        assert entry["tool_args"] == "command=ls"
        assert "command=ls" in entry["content"]

    def test_legacy_three_arg_write_has_no_tool_keys(self, tmp_path, monkeypatch):
        """旧式 3-arg 调用(user/assistant)不引入 tool 字段 — 向后兼容"""
        root = tmp_path / "history"
        monkeypatch.setattr(
            "core.memory.conversation_ledger.HISTORY_ROOT", root
        )
        append_entry("u1", "s1", "assistant", "done", task="t")
        entry = json.loads(
            next(root.glob("u1/*.jsonl")).read_text().strip().splitlines()[-1]
        )
        assert "tool" not in entry
        assert "tool_success" not in entry
        assert "tool_args" not in entry

    def test_tool_role_without_tool_name_skips_metadata(self, tmp_path, monkeypatch):
        """role=tool 但未给 tool 名 → 不写 tool 字段(不误造空元数据)"""
        root = tmp_path / "history"
        monkeypatch.setattr(
            "core.memory.conversation_ledger.HISTORY_ROOT", root
        )
        append_entry("u1", "s1", "tool", "某条流水")
        entry = json.loads(
            next(root.glob("u1/*.jsonl")).read_text().strip().splitlines()[-1]
        )
        assert entry["role"] == "tool"
        assert "tool" not in entry
        assert "tool_success" not in entry

    def test_system_role_verdict_keeps_tool_metadata(self, tmp_path, monkeypatch):
        """2026-11-09: 质检门的判定写成 role=system, 元数据不许被丢掉。

        旧实现只在 `role == "tool"` 时落 tool/tool_success/tool_args →
        质检结论在 JSONL 里只剩正文，事后无法按 `tool=quality_gate` 过滤
        "哪些任务被验收员拦过 / 催改过几次"。
        """
        root = tmp_path / "history"
        monkeypatch.setattr(
            "core.memory.conversation_ledger.HISTORY_ROOT", root
        )
        append_entry(
            "u1", "s1", "system",
            "交付验收未通过（已催改 2 次）: 输出为空或仅为占位符",
            task="写 calc 说明",
            tool="quality_gate",
            tool_success=False,
            tool_args="写 calc 说明",
        )
        entry = json.loads(
            next(root.glob("u1/*.jsonl")).read_text().strip().splitlines()[-1]
        )
        assert entry["role"] == "system"
        assert entry["tool"] == "quality_gate"
        assert entry["tool_success"] is False
        assert entry["tool_args"] == "写 calc 说明"
        assert "占位符" in entry["content"]


class TestLedgerSearchSeesToolRows:
    def test_search_hits_tool_entries_by_tool_name(self, tmp_path, monkeypatch):
        """search() 能命中 role=tool 行(按工具名/参数搜"之前跑了什么命令")"""
        root = tmp_path / "history"
        monkeypatch.setattr(
            "core.memory.conversation_ledger.HISTORY_ROOT", root
        )
        append_entry("u1", "s1", "user", "分析项目并生成报告", task="分析项目")
        append_entry(
            "u1", "s1", "tool",
            "[path=/Users/x/report.html → ✅ written 1234 bytes",
            task="分析项目",
            tool="write_file",
            tool_success=True,
            tool_args="path=/Users/x/report.html",
        )
        from core.memory.conversation_ledger import search
        # 搜索词同时命中 tool 名(在 content 里) 和参数值(在 content+tool_args 里)
        hits = search("write_file report.html", "u1")
        assert any(h.get("role") == "tool" for h in hits), "工具流水行应可被检索"
        assert any("report.html" in h.get("tool_args", "") for h in hits)
