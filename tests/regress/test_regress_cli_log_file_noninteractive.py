"""回归: 非交互模式 init_logger() 吞掉 --log-file 建的 file handler.

根因: cli.py main() 非交互分支曾裸调 init_logger() (无参), 其内部先 removeHandler
清光所有 handler 再只建 console(WARNING+) — 导入期 enhanced_cli._pre_init_logger()
按 argv --log-file/-l/-d 建好的 file handler(INFO+) 被二次初始化清掉。
后果: 非交互运行 (python cli.py --log-file x "/run ...") 的 INFO 日志
(如 "P1 滑窗裁剪"/"V1 8-layer压缩") 永远落不了盘, 真实验证看不见压缩触发。
修复位置: cli.py _init_noninteractive_logging() 尊重 AGENT_LOG_FILE env。
"""

import importlib.util
import logging
import sys
from pathlib import Path

from cli.logging_system import init_logger

_CLI_PY = Path(__file__).resolve().parents[2] / "cli.py"
# `import cli` 会命中 cli/ 包而非根目录 cli.py, 按路径显式加载入口模块
_spec = importlib.util.spec_from_file_location("_xiaolei_cli_entry", _CLI_PY)
cli_module = importlib.util.module_from_spec(_spec)
sys.modules["_xiaolei_cli_entry"] = cli_module
_spec.loader.exec_module(cli_module)


def _file_handlers():
    return [h for h in logging.root.handlers
            if isinstance(h, logging.FileHandler)]


def _console_handlers():
    return [h for h in logging.root.handlers
            if isinstance(h, logging.StreamHandler)
            and not isinstance(h, logging.FileHandler)]


def _reset_root():
    for h in logging.root.handlers[:]:
        logging.root.removeHandler(h)


def test_noninteractive_init_respects_agent_log_file(tmp_path, monkeypatch):
    """cli._init_noninteractive_logging 必须保留 file handler (修复点)"""
    log_file = tmp_path / "agent.log"
    monkeypatch.setenv("AGENT_LOG_FILE", str(log_file))
    monkeypatch.delenv("AGENT_ENABLE_CONSOLE_LOG", raising=False)
    _reset_root()
    try:
        # 模拟导入期 _pre_init_logger 按 argv 建好的状态
        init_logger(log_file=str(log_file), log_to_console=True)
        assert _file_handlers(), "前置: file handler 应已存在"
        # 非交互分支二次初始化 (修复前: 裸调 → file handler 被清)
        cli_module._init_noninteractive_logging()
        assert _file_handlers(), \
            "二次初始化后 file handler 不应被清掉 (INFO 需落盘)"
        logging.getLogger("core.multi_agent_v2.agents.context_budget").info(
            "P1 滑窗裁剪: 模拟触发")
        for h in _file_handlers():
            h.flush()
        assert "P1 滑窗裁剪" in log_file.read_text(encoding="utf-8"), \
            "INFO 压缩日志必须写入 --log-file"
    finally:
        _reset_root()


def test_no_console_env_disables_console(tmp_path, monkeypatch):
    log_file = tmp_path / "dual.log"
    monkeypatch.setenv("AGENT_LOG_FILE", str(log_file))
    monkeypatch.setenv("AGENT_ENABLE_CONSOLE_LOG", "false")
    _reset_root()
    try:
        cli_module._init_noninteractive_logging()
        assert _file_handlers(), "file handler 应存在"
        assert not _console_handlers(), \
            "AGENT_ENABLE_CONSOLE_LOG=false 时 console 应关闭"
    finally:
        _reset_root()


def test_console_handler_level_is_warning_only(tmp_path, monkeypatch):
    """console 默认 WARNING（只看告警），不刷所有 INFO 日志；
    XIAOLEI_CONSOLE_LOG_LEVEL=INFO 可恢复完整 INFO 显示。"""
    _reset_root()
    try:
        monkeypatch.delenv("XIAOLEI_CONSOLE_LOG_LEVEL", raising=False)
        init_logger(log_file=None, log_to_console=True)
        cons = _console_handlers()
        assert cons, "console handler 应存在"
        assert all(h.level == logging.WARNING for h in cons), \
            "console 默认应显示 WARNING+"
    finally:
        _reset_root()


def test_console_handler_level_respects_env(tmp_path, monkeypatch):
    """XIAOLEI_CONSOLE_LOG_LEVEL 可把 console 级别改回 WARNING（或别的级别）。"""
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


class TestParseExtraArgsLogValue:
    """--log-file 的值不得漏进命令串 (2026-10-06 修复)"""

    def _parse(self, argv):
        return cli_module._parse_extra_args(argv)

    def test_space_form_value_skipped(self):
        assert self._parse(["--log-file", "/tmp/x.log", "/run", "foo"]) \
            == ["/run", "foo"]

    def test_short_form_value_skipped(self):
        assert self._parse(["-l", "/tmp/x.log", "/run", "foo"]) == ["/run", "foo"]

    def test_eq_form_still_skipped(self):
        assert self._parse(["--log-file=/tmp/x.log", "/run", "foo"]) \
            == ["/run", "foo"]

    def test_value_flag_not_last(self):
        """值后面跟多个 token 时只吞一个值"""
        assert self._parse(["/run", "-l", "x.log", "a", "b"]) == ["/run", "a", "b"]

    def test_dangling_value_flag_no_crash(self):
        assert self._parse(["--log-file"]) == []

    def test_bool_flags_unchanged(self):
        assert self._parse(["--no-console-log", "/run", "foo"]) == ["/run", "foo"]
