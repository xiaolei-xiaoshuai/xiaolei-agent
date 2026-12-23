"""回归: 子代理"读取完整性"守卫不误伤 (glob 排除 + shell 读取证据 + 终态落盘)。

根因 (2026-09-20 审计, deepseek-harness 分析实测):
1) task 文案里的 glob (packages/*/*/package.json) 被 _extract_expected_reads 解析成
   "期望必读文件", 但 glob 永远不等于一次实际 read_file → 必误驳回;
2) 子代理用 `head -40 BENCHMARK.md` / `cat` / `grep` 读取时, 守卫只认 read_file
   ground truth → 全部误判"读取不完整" → orchestrate 子任务 ✗ → 父代理弃用结果
   自己重做 → 撞"探查意图重复"拦截 → 会话烂尾;
3) 同步路径 (task/orchestrate) 完成后从不回写会话文件 → subagent_sessions 永远 pending。
"""
import json

from core.multi_agent_v2.agents.subagent.spawn import (
    _extract_expected_reads,
    _missing_expected_reads,
)


def test_glob_tokens_excluded_from_expected_reads():
    r = _extract_expected_reads(
        "分析 monorepo 包结构，枚举 packages/*/*/package.json 与 tsconfig.json"
    )
    assert not any("*" in p for p in r), "glob 模式不得计入必读: %s" % r
    assert "tsconfig.json" in r, "显式枚举的普通文件仍要保留"


def test_shell_read_counts_as_evidence():
    task = "读取 AGENTS.md BENCHMARK.md 并总结"
    tool_results = [
        {"success": True, "tool_call": {"name": "read_file", "arguments": {"path": "AGENTS.md"}}},
        {"success": True, "tool_call": {"name": "execute_shell",
                                        "arguments": {"command": "cd /x && head -40 BENCHMARK.md 2>/dev/null"}}},
    ]
    assert _missing_expected_reads(task, tool_results) == []


def test_true_missing_still_rejected():
    task = "读取 AGENTS.md BENCHMARK.md 并总结"
    tool_results = [
        {"success": True, "tool_call": {"name": "read_file", "arguments": {"path": "AGENTS.md"}}},
    ]
    missing = _missing_expected_reads(task, tool_results)
    assert any("BENCHMARK.md" in m for m in missing), "真没读的文件仍要驳回"


def test_no_enumeration_skips_guard():
    assert _missing_expected_reads("整理项目疑点，重点看压缩逻辑", []) == []


def test_failed_shell_not_evidence():
    task = "读取 REPORT.md 并总结"
    tool_results = [
        {"success": False, "tool_call": {"name": "execute_shell",
                                         "arguments": {"command": "head REPORT.md"}}},
    ]
    assert _missing_expected_reads(task, tool_results) == ["REPORT.md"]
