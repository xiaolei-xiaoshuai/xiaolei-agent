"""回归守卫: 启动期「运行状态」INFO 行控制台静音、文件日志保留 (2026-11-08 启动屏噪音).

## 用户现场

重启 CLI 启动屏被三条 INFO 状态行刷屏 (非红, 但触发 Orca 翻页器 "Press ENTER to
continue"):
  · `INFO 会话已初始化: {sid}, user_id=…`            (enhanced_cli:301)
  · `INFO 插件MCP连接成功: [ … ]`                     (enhanced_cli:732)
  · `INFO 子代理启动重扫: re-admit N 个终态后台任务`  (enhanced_cli:745)

## 修法 (cli/logging_system.py)

`SimpleLogger._write` 对这几个启动独有前缀的 **INFO** 行跳过控制台 print,
**文件日志照写** (排查可查, 连接情况敲 /mcp)。口径同 `_McpBootNoiseFilter`
(2026-10-20)。红线: 只作用 INFO 级 — 同名前缀的 **WARNING** (如 `子代理启动重扫失败`)
必须仍上屏, 别吞真告警。

## 守卫目标 (TDD 先红后绿)

  1. `_is_boot_status_muted`: 三个启动前缀 @ INFO → 静音; @ 非 INFO (WARNING/ERROR/
     SUCCESS/DEBUG) → 不静音; 普通 INFO → 不静音; None 安全。
  2. `SimpleLogger._write` 端到端: 静音 INFO 不上屏但**写入文件**; 普通 INFO 上屏;
     撞静音前缀的 WARNING 仍上屏 (不被误吞)。
"""
import pytest

from cli.logging_system import (
    LogLevel,
    SimpleLogger,
    _BOOT_STATUS_MUTE_PREFIXES,
    _is_boot_status_muted,
    get_logger,
)

_MUTE_PREFIXES = ("插件MCP连接成功", "子代理启动重扫", "会话已初始化")


@pytest.fixture
def fresh_logger(tmp_path):
    """一份干净的 SimpleLogger (重置单例) + 指向 tmp 的日志文件。"""
    SimpleLogger._instance = None
    SimpleLogger._initialized = False
    lg = get_logger()
    lg.set_log_file(str(tmp_path / "boot.log"))
    lg.set_log_to_console(True)
    yield lg
    SimpleLogger._instance = None
    SimpleLogger._initialized = False


class TestIsBootStatusMuted:
    def test_prefixes_cover_all_three_boot_lines(self):
        assert set(_MUTE_PREFIXES) == set(_BOOT_STATUS_MUTE_PREFIXES)

    @pytest.mark.parametrize("prefix", _MUTE_PREFIXES)
    def test_boot_prefix_at_info_is_muted(self, prefix):
        assert _is_boot_status_muted(f"{prefix} xxx", LogLevel.INFO) is True

    def test_plain_info_not_muted(self):
        assert _is_boot_status_muted("一条普通运行信息", LogLevel.INFO) is False

    @pytest.mark.parametrize("prefix", _MUTE_PREFIXES)
    @pytest.mark.parametrize("level", [LogLevel.WARNING, LogLevel.ERROR,
                                        LogLevel.SUCCESS, LogLevel.DEBUG])
    def test_boot_prefix_at_non_info_never_muted(self, prefix, level):
        """撞静音前缀的 WARNING (如 `子代理启动重扫失败`) 绝不上静默 — 别吞真告警。"""
        assert _is_boot_status_muted(prefix, level) is False

    def test_none_and_empty_safe(self):
        assert _is_boot_status_muted(None, LogLevel.INFO) is False
        assert _is_boot_status_muted("", LogLevel.INFO) is False


class TestSimpleLoggerWrite:
    def test_muted_info_suppressed_from_console_but_kept_in_file(self, fresh_logger, capsys):
        fresh_logger.info("插件MCP连接成功: ['a', 'b']")
        out = capsys.readouterr().out
        assert "插件MCP连接成功" not in out, "启动状态 INFO 必须控制台静音"
        content = open(fresh_logger._log_file, encoding="utf-8").read()
        assert "插件MCP连接成功" in content, "文件日志必须保留 (排查可查)"

    def test_session_init_line_muted(self, fresh_logger, capsys):
        fresh_logger.info("会话已初始化: abc123, user_id=default_user")
        assert "会话已初始化" not in capsys.readouterr().out

    def test_rescan_line_muted(self, fresh_logger, capsys):
        fresh_logger.info("子代理启动重扫: re-admit 193 个终态后台任务")
        assert "子代理启动重扫" not in capsys.readouterr().out

    def test_plain_info_still_prints(self, fresh_logger, capsys):
        fresh_logger.info("一条普通运行信息 something")
        assert "一条普通运行信息 something" in capsys.readouterr().out

    def test_warning_sharing_mute_prefix_still_prints(self, fresh_logger, capsys):
        """`子代理启动重扫失败` 是 WARNING (重扫真出问题), 前缀撞上 mute 名单也必须上屏。"""
        fresh_logger.warning("子代理启动重扫失败（非致命）: boom")
        assert "子代理启动重扫失败" in capsys.readouterr().out
