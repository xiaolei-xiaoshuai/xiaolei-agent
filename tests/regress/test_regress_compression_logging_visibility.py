"""回归: 上下文压缩日志在 CLI 端可见 + TUI 底栏压缩快照。

覆盖:
1. init_logger() console handler 默认级别为 INFO (便于看到 P1 压缩触发等 INFO 日志)
2. XIAOLEI_CONSOLE_LOG_LEVEL=WARNING 可恢复旧“只看告警”行为
3. context_budget.get_last_compression() 未压缩时返回 None
4. 压缩记录写入后，get_last_compression() 返回带条数/释放字符/模式的文本
5. 超过 TTL (60s) 后 get_last_compression() 返回 None
6. cli.tui_chrome.status_lines 在有压缩快照时渲染 📦 压缩 段，无时不渲染
"""

import logging
import os
import time
from unittest.mock import patch

from cli.logging_system import init_logger
from cli.tui_chrome import ChromeInfo, status_lines
from core.multi_agent_v2.agents import context_budget as cb


def _reset_root():
    import logging as _logging

    for h in _logging.root.handlers[:]:
        _logging.root.removeHandler(h)


def _console_handlers():
    import logging as _logging

    return [
        h
        for h in _logging.root.handlers
        if isinstance(h, _logging.StreamHandler)
        and not isinstance(h, _logging.FileHandler)
    ]


def test_console_default_level_is_warning(tmp_path, monkeypatch):
    """console 默认 WARNING，只看告警；压缩触发通过 context_budget 直接 print 显示。"""
    _reset_root()
    try:
        monkeypatch.delenv("XIAOLEI_CONSOLE_LOG_LEVEL", raising=False)
        init_logger(log_file=None, log_to_console=True)
        cons = _console_handlers()
        assert cons, "console handler 应存在"
        assert all(h.level == logging.WARNING for h in cons), \
            "console 默认应显示 WARNING+，不刷所有 INFO 日志"
    finally:
        _reset_root()


def test_console_level_respects_env_warning(tmp_path, monkeypatch):
    """XIAOLEI_CONSOLE_LOG_LEVEL=WARNING 可把 console 改回只显示 WARNING+。"""
    _reset_root()
    try:
        monkeypatch.setenv("XIAOLEI_CONSOLE_LOG_LEVEL", "WARNING")
        init_logger(log_file=None, log_to_console=True)
        cons = _console_handlers()
        assert cons, "console handler 应存在"
        assert all(h.level == logging.WARNING for h in cons), \
            "XIAOLEI_CONSOLE_LOG_LEVEL=WARNING 时 console 应只显示 WARNING+"
    finally:
        _reset_root()


def test_console_level_respects_env_debug(tmp_path, monkeypatch):
    """XIAOLEI_CONSOLE_LOG_LEVEL=DEBUG 可把 console 改成 DEBUG。"""
    _reset_root()
    try:
        monkeypatch.setenv("XIAOLEI_CONSOLE_LOG_LEVEL", "DEBUG")
        init_logger(log_file=None, log_to_console=True)
        cons = _console_handlers()
        assert cons, "console handler 应存在"
        assert all(h.level == logging.DEBUG for h in cons), \
            "XIAOLEI_CONSOLE_LOG_LEVEL=DEBUG 时 console 应显示 DEBUG+"
    finally:
        _reset_root()


def test_get_last_compression_none_before_any(monkeypatch):
    """未做过压缩时，get_last_compression() 返回 None。"""
    # 把 module-level 状态重置
    cb._LAST_COMPRESSION["count"] = 0
    cb._LAST_COMPRESSION["ts"] = 0.0
    assert cb.get_last_compression() is None


def test_get_last_compression_after_record(monkeypatch):
    """记录压缩后，get_last_compression() 返回格式化文本。"""
    cb._LAST_COMPRESSION["count"] = 7
    cb._LAST_COMPRESSION["freed"] = 12345
    cb._LAST_COMPRESSION["ts"] = time.time()
    cb._LAST_COMPRESSION["mode"] = "LLM"
    try:
        text = cb.get_last_compression()
        assert text is not None
        assert "7条" in text
        assert "12345字符" in text
        assert "LLM" in text
        assert "📦" in text
    finally:
        cb._LAST_COMPRESSION["count"] = 0
        cb._LAST_COMPRESSION["ts"] = 0.0


def test_get_last_compression_expires_after_ttl(monkeypatch):
    """超过 TTL (60s) 后，get_last_compression() 返回 None。"""
    cb._LAST_COMPRESSION["count"] = 3
    cb._LAST_COMPRESSION["freed"] = 100
    cb._LAST_COMPRESSION["ts"] = time.time() - 120  # 已过 2 分钟
    cb._LAST_COMPRESSION["mode"] = "模板"
    try:
        assert cb.get_last_compression() is None
    finally:
        cb._LAST_COMPRESSION["count"] = 0
        cb._LAST_COMPRESSION["ts"] = 0.0


def test_status_lines_renders_compression_when_present():
    """status_lines 在 info.compression 非空时渲染 📦 压缩 段。"""
    info = ChromeInfo(
        mode="默认",
        activity="",
        thinking_status="",
        compression="📦 压缩 5条 → 释放 3000字符 (LLM)",
    )
    lines = status_lines(120, info)
    line2 = lines[1]
    joined = "".join(t for _, t in line2)
    assert "📦 压缩 5条 → 释放 3000字符 (LLM)" in joined, \
        f"压缩快照应出现在第二行状态栏: {joined}"


def test_status_lines_no_compression_segment_when_empty():
    """info.compression 为空时，第二行不应出现压缩段。"""
    info = ChromeInfo(
        mode="默认",
        activity="",
        thinking_status="",
        compression="",
    )
    lines = status_lines(120, info)
    line2 = lines[1]
    joined = "".join(t for _, t in line2)
    assert "📦" not in joined, \
        f"无压缩快照时不应出现压缩段: {joined}"
    assert "压缩" not in joined, \
        f"无压缩快照时不应出现压缩文本: {joined}"
