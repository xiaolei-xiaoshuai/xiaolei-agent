"""回归守卫: 工程化能力档3 —— 结构化状态传递 (2026-12-04)

钉死：
  ① 从账本工具流水提取 已完成文件 / 最后失败命令+退出码+失败项 / 阻塞点
  ② 纯函数，失败/空数据安全静默
  ③ build_continuation_context 注入结构化块
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.memory import structured_state as ss


# 模拟 conversation_ledger 的工具流水事件（正序）
ENTRIES = [
    {"role": "tool", "tool": "write_file", "tool_success": True,
     "tool_args": "path=/tmp/a.py", "content": "写入成功"},
    {"role": "tool", "tool": "execute_shell", "tool_success": False,
     "tool_args": "command=python3 /tmp/a.py", "content": "Traceback (most recent call last)\nAssertionError"},
    {"role": "tool", "tool": "write_file", "tool_success": True,
     "tool_args": "path=/tmp/b.py", "content": "写入成功"},
]


class TestExtractWrittenFiles:
    def test_extracts_success_writes(self):
        files = ss.extract_written_files(ENTRIES)
        assert "/tmp/a.py" in files and "/tmp/b.py" in files

    def test_skips_failed_writes(self):
        entries = [{"tool": "write_file", "tool_success": False, "tool_args": "path=/tmp/x.py"}]
        assert "/tmp/x.py" not in ss.extract_written_files(entries)

    def test_empty(self):
        assert ss.extract_written_files([]) == []


class TestExtractLastFailure:
    def test_finds_last_failure_with_exit_code(self):
        entries = ENTRIES + [{
            "tool": "execute_shell", "tool_success": False,
            "tool_args": "command=pytest tests/", "content": "FAILED 2 passed\nexit code 2",
        }]
        f = ss.extract_last_failure(entries)
        assert "pytest" in f["command"]
        assert f["exit_code"] == 2
        assert any("FAILED" in s for s in f["signals"])

    def test_shell_failure_signal_even_if_tool_success_true(self):
        # 关键：execute_shell 工具层 success=True 但内容 Traceback —— 也应判失败
        entries = [{"tool": "execute_shell", "tool_success": True,
                    "tool_args": "command=python verify.sh", "content": "Traceback ... AssertionError"}]
        f = ss.extract_last_failure(entries)
        assert "verify.sh" in f["command"]
        assert f["signals"], "应捕到失败信号"

    def test_no_failure(self):
        f = ss.extract_last_failure([{"tool": "write_file", "tool_success": True, "content": "ok"}])
        assert f["command"] == ""

    def test_blocker_prefers_exit_reason(self):
        assert ss.extract_blocker(ENTRIES, "completion_contract_unmet") == "completion_contract_unmet"


class TestStructuredStateBlock:
    def test_renders_all_fields(self):
        block = ss.build_structured_state_block(ENTRIES, exit_reason="quality_check_failed")
        assert "<结构化续接状态>" in block
        assert "已完成文件" in block and "/tmp/b.py" in block
        assert "最后一次失败命令" in block
        assert "退出码" in block
        assert "阻塞点" in block and "quality_check_failed" in block

    def test_empty_no_block(self):
        assert ss.build_structured_state_block([]) == ""

    def test_max_chars_cap(self):
        block = ss.build_structured_state_block(ENTRIES, max_chars=150)
        assert len(block) <= 150


class TestContinuationInjection:
    def test_build_continuation_has_structured_block(self, monkeypatch, tmp_path):
        src = (PROJECT_ROOT / "core/memory/task_continuation.py").read_text()
        assert "build_structured_state_block" in src
        assert "<结构化续接状态>" in (PROJECT_ROOT / "core/memory/structured_state.py").read_text()

    def test_get_block_silent_on_missing_session(self):
        assert ss.get_structured_state_block("no-such-session-id", "default_user") == ""
