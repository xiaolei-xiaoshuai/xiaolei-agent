"""简化日志系统 - CLI专用

提供简洁的日志记录功能，支持不同级别和输出格式。
支持同时输出到终端和日志文件。
"""

import logging
import os
import sys
import time
from datetime import datetime
from enum import Enum
from typing import Optional
from pathlib import Path

from cli.colors import CliColors, ansi


class LogLevel(Enum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    SUCCESS = "SUCCESS"


class SimpleLogger:
    """简化日志类 - 支持双终端输出"""
    
    _instance = None
    _initialized = False
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance
    
    def _ensure_init(self):
        """延迟初始化 - 确保只在首次使用时初始化"""
        if not SimpleLogger._initialized:
            self._level = LogLevel.INFO
            self._show_timestamp = True
            self._log_file = None
            self._log_to_console = True
            SimpleLogger._initialized = True
    
    def set_level(self, level: LogLevel):
        """设置日志级别"""
        self._ensure_init()
        self._level = level
    
    def set_log_file(self, filepath: str):
        """设置日志文件"""
        self._ensure_init()
        # 确保日志目录存在
        log_dir = Path(filepath).parent
        log_dir.mkdir(parents=True, exist_ok=True)
        self._log_file = filepath
    
    def set_log_to_console(self, enable: bool):
        """设置是否输出到终端"""
        self._ensure_init()
        self._log_to_console = enable
    
    def _format_message(self, level: LogLevel, message: str, with_color: bool = True) -> str:
        """格式化日志消息"""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        
        level_colors = {
            LogLevel.DEBUG: ansi['gray'],
            LogLevel.INFO: ansi['cyan'],
            LogLevel.WARNING: ansi['yellow'],
            LogLevel.ERROR: ansi['red'],
            LogLevel.SUCCESS: ansi['green'],
        }

        level_icons = {
            LogLevel.DEBUG: "🔍",
            LogLevel.INFO: "ℹ️",
            LogLevel.WARNING: "⚠️",
            LogLevel.ERROR: "❌",
            LogLevel.SUCCESS: "✅",
        }

        color = level_colors.get(level, ansi['white'])
        icon = level_icons.get(level, "📝")

        if with_color:
            if self._show_timestamp:
                return f"{timestamp} | {color}{icon} {level.value}{ansi['end']} | {message}"
            return f"{color}{icon} {level.value}{ansi['end']} | {message}"
        else:
            # 无颜色版本，用于日志文件
            if self._show_timestamp:
                return f"{timestamp} | {icon} {level.value} | {message}"
            return f"{icon} {level.value} | {message}"
    
    def _write(self, level: LogLevel, message: str):
        """写入日志"""
        self._ensure_init()
        # 输出到终端（带颜色）
        # 2026-10-28 方案A 补口: SimpleLogger 走 print, 不经过 logging.root —
        # `_InfraNoiseFilter` 管不到它。执行期视图活跃时基建 WARNING 同样汇入
        # StreamView 的 `△` 计数器, 否则 cli 侧一条红字就能打穿活动线。
        if self._log_to_console and not _capture_infra(message, level=level) \
                and not _is_boot_status_muted(message, level=level):
            _settle_active_line()   # 非基建 WARNING/ERROR 直接 print → 先落定活动线, 不撕行
            print(self._format_message(level, message, with_color=True))
        
        # 输出到日志文件（无颜色）
        if self._log_file:
            try:
                with open(self._log_file, "a", encoding="utf-8") as f:
                    f.write(self._format_message(level, message, with_color=False) + "\n")
            except Exception as e:
                # 如果写入失败，尝试输出到终端
                if self._log_to_console:
                    print(f"❌ 日志写入失败: {e}")
    
    def debug(self, message: str):
        """调试日志"""
        self._ensure_init()
        if self._level.value <= LogLevel.DEBUG.value:
            self._write(LogLevel.DEBUG, message)
    
    def info(self, message: str):
        """信息日志"""
        self._ensure_init()
        if self._level.value <= LogLevel.INFO.value:
            self._write(LogLevel.INFO, message)
    
    def warning(self, message: str):
        """警告日志"""
        self._ensure_init()
        if self._level.value <= LogLevel.WARNING.value:
            self._write(LogLevel.WARNING, message)
    
    def error(self, message: str):
        """错误日志"""
        self._ensure_init()
        if self._level.value <= LogLevel.ERROR.value:
            self._write(LogLevel.ERROR, message)
    
    def success(self, message: str):
        """成功日志"""
        self._ensure_init()
        if self._level.value <= LogLevel.SUCCESS.value:
            self._write(LogLevel.SUCCESS, message)


def get_logger() -> SimpleLogger:
    """获取日志实例"""
    return SimpleLogger()


class _McpBootNoiseFilter(logging.Filter):
    """屏蔽 MCP 启动期的状态刷屏 (只影响终端, 文件日志照旧)。

    2026-10-20 用户反馈: 一进 CLI 先滚 6 行
      "MCP 服务器 'filesystem' 已配置/连接, 先断后连…"
      "MCP 工具 read_file (来自 filesystem) 丢弃: 与内置工具 read_file 同名…"
    这些是运行状态, 不是异常。要看连接情况应该敲 `/mcp`。
    """

    _PREFIXES = ("MCP 服务器 '", "MCP 工具 ")

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not msg.startswith(self._PREFIXES)


# 启动期「运行状态」INFO 行控制台静音、文件日志保留 (2026-11-08 启动屏噪音)。
# 三条启动独有前缀的 INFO 跳过控制台 print, 文件日志照写。同名前缀的 WARNING
# (如 `子代理启动重扫失败`) 必须仍上屏, 不被误吞。
_BOOT_STATUS_MUTE_PREFIXES = ("插件MCP连接成功", "子代理启动重扫", "会话已初始化")


def _is_boot_status_muted(msg: str, level: Optional[LogLevel] = None) -> bool:
    """启动状态 INFO 行是否控制台静音。

    只有 level == LogLevel.INFO 且消息以三个启动前缀之一开头时返回 True。
    非 INFO 级别、空消息、None 消息 → False。
    """
    if level is not LogLevel.INFO:
        return False
    if not msg:
        return False
    return msg.startswith(_BOOT_STATUS_MUTE_PREFIXES)


_INFRA_KEYS = ("限速排队", "fail-open", "fail_open", "全后端不可用",
               "恢复重试", "在限流", "queue_stalled", "心跳")


def _is_infra_message(msg: str) -> bool:
    """基建类 WARNING 的关键词判定 (429 退避不在内: THROTTLE 事件已计, 防双计)。"""
    return any(k in str(msg or "") for k in _INFRA_KEYS)


def _settle_active_line() -> None:
    """任何直接 print 到 stdout 的日志写屏前, 把活跃 StreamView 的活动线落定一次。

    真机 (2026-10-28 20:03 /task): `MCP filesystem …只放行 /tmp` 那条 WARNING
    不进 `_INFRA_KEYS` (它是安全提示, 不该折叠), 经 console handler 直接打到
    stdout, 撞在正挂着 `\\r` 的活动线尾巴上 → 撕成一行。这里在**写屏前**落定
    活动线 (幂等: 没挂着就是 no-op), 日志照常显示, 只是不再撕行。

    单一调用点放在模块级, 避免 `SimpleLogger._write` 与 console handler 两处
    各引一遍 stream_view 造成循环导入 (logging_system 在启动早期被 import)。
    无活跃视图 / 非执行期 / 任何异常 → 零动作, 绝不影响主流程。
    """
    try:
        from cli.stream_view import active_stream_view
        view = active_stream_view()
        if view is not None:
            view.settle_for_print()
    except Exception:
        pass


class _ConsoleSettleFilter(logging.Filter):
    """console handler 写屏前落定活动线 (2026-10-28 方案A 收口 · 通用落定)。

    为什么是 filter 而不是 handler: `StreamHandler.emit` 里 `self.stream.write`
    之前没有可插的钩子, 而 filter 是每条 record 的固定前置点 (且返回 True 后
    正常打印, 内容一个字不改)。整批一次: `logging` 每条 record 一个 filter 调用,
    不逐条重复落定 (第二次起 `settle_for_print` 自身 no-op)。

    分工: `_InfraNoiseFilter` 管"折叠" (基建 429 类静音进 △), 本 filter 管
    "落定" (其余 WARNING 照常显示, 但不许接在 `\\r` 活动线尾巴上)。
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        _settle_active_line()
        return True


def _capture_infra(msg: str, level: Optional[LogLevel] = None) -> bool:
    """基建 WARNING → 活跃 StreamView 的 `△` 计数器 (终端静音)。

    返回 True = 已汇入, 调用方跳过终端打印; 文件日志照旧写。
    视图未激活 / 非基建消息 / 非 WARNING+ / 任何异常 → False (放行, 与旧行为一致)。

    两条通道共用这一个入口:
      · logging.root 的 `_InfraNoiseFilter` (引擎侧 logger.warning)
      · `SimpleLogger._write` (cli 侧 log_warning, 直接 print, 不经过 root)
    原先只有前者, 后者会绕过过滤器把红字打在活动线上 (2026-10-28 自查遗留)。
    """
    try:
        if level is not None and level not in (LogLevel.WARNING, LogLevel.ERROR):
            return False
        if not _is_infra_message(msg):
            return False
        from cli.stream_view import active_stream_view
        view = active_stream_view()
        if view is None:
            return False
        view.note_infra(str(msg))
        return True
    except Exception:
        return False


class _InfraNoiseFilter(logging.Filter):
    """基础设施事件降噪 (2026-10-28 方案A 单流时间线 · 只影响终端, 文件照旧)。

    引擎执行期的一类 WARNING 对终端是纯噪音 (用户截图实锤): "Agnes 限速排队超时 →
    fail-open 放行" / "LLM 全后端不可用/恢复重试" / "provider 心跳在限流" —
    它们在流里被折叠成一行 `△ 基础设施事件 ×N (最新: …)` 摘要 (cli/stream_view
    的渲染职责), 这里只负责把 raw 消息汇入计数器。

    **口径防重复**: provider 429 退避已在 bus 上有结构化事件 (EventKind.THROTTLE,
    llm_backend 已发) — 包含"429"/"退避"字样的消息不汇入 (StreamView 那边会算),
    只接其余基础设施类。StreamView 未激活 (REPL 空闲/无 guard) → 放行照旧滚屏,
    行为与方案 A 之前一致 (`看红字判断 LLM 死活` 的老习惯不破坏)。
    """

    _KEYS = _INFRA_KEYS   # 兼容旧引用 (测试/文档), 单一来源在模块级

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not _capture_infra(msg)


def init_logger(log_file: str = None, log_to_console: bool = True):
    """初始化日志系统 - 控制台默认 WARNING（只看告警），文件记录 INFO+。
    压缩触发等关键事件由 context_budget 直接 print 到终端，不受 console
    级别影响；MCP 启动噪音与基建 WARNING 仍由 filter 过滤，不刷屏。"""
    import logging

    # 清理所有已存在的 logging handler
    for handler in logging.root.handlers[:]:
        logging.root.removeHandler(handler)

    # root 保持 INFO，让所有记录通过；具体在哪里显示由 handler 级别决定。
    logging.root.setLevel(logging.INFO)

    # 文件 handler（记录所有 INFO 及以上）
    if log_file:
        file_handler = logging.FileHandler(log_file, encoding='utf-8')
        file_handler.setFormatter(logging.Formatter('%(asctime)s | %(levelname)s | %(message)s'))
        file_handler.setLevel(logging.INFO)
        logging.root.addHandler(file_handler)

    # 控制台 handler（默认 WARNING，只看告警；XIAOLEI_CONSOLE_LOG_LEVEL 可覆盖）。
    # 压缩触发等关键事件由 context_budget 直接 print，不受此级别限制。
    if log_to_console:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(logging.Formatter(
            '%(asctime)s | %(levelname)s | %(message)s'))
        _env_level = os.environ.get("XIAOLEI_CONSOLE_LOG_LEVEL", "WARNING").upper()
        console_handler.setLevel(getattr(logging, _env_level, logging.WARNING))
        # 2026-10-20: MCP 启动噪音 (每个 server 一行"先断后连"、每个同名工具一行
        # "丢弃") 对用户没意义 —— 他要看连接状态就敲 /mcp。文件日志仍然保留,
        # 排查时可查; 守卫 test_regress_mcp_same_name_dedup 断言的 WARNING 也不受影响。
        console_handler.addFilter(_McpBootNoiseFilter())
        console_handler.addFilter(_InfraNoiseFilter())
        # 2026-10-28 方案A 收口 (通用落定): console handler 每次 emit 前, 把活跃
        # StreamView 挂在底部的 `\r` 活动线落定一次 —— 防**任何**直接打到 stdout 的
        # 日志 (MCP 白名单 WARNING 这类不进 _INFRA_KEYS 折叠的通道) 接在活动线尾巴上
        # 撕成一行。日志内容照常显示, 只是不再撕行。
        console_handler.addFilter(_ConsoleSettleFilter())
        logging.root.addHandler(console_handler)
    elif log_file:
        # 只有文件日志（双终端模式下控制台无日志输出）
        pass
    else:
        # 纯控制台且无文件：按 XIAOLEI_CONSOLE_LOG_LEVEL 决定（默认 WARNING）
        _env_level = os.environ.get("XIAOLEI_CONSOLE_LOG_LEVEL", "WARNING").upper()
        logging.basicConfig(
            level=getattr(logging, _env_level, logging.WARNING),
            format='%(asctime)s | %(levelname)s | %(message)s'
        )

    # 初始化我们的日志系统
    logger = get_logger()
    if log_file:
        logger.set_log_file(log_file)
    logger.set_log_to_console(log_to_console)
    if not log_to_console:
        from cli.logging_system import LogLevel
        logger.set_level(LogLevel.WARNING)
    
    return logger


# 便捷函数
def log_debug(message: str):
    get_logger().debug(message)


def log_info(message: str):
    get_logger().info(message)


def log_warning(message: str):
    get_logger().warning(message)


def log_error(message: str):
    get_logger().error(message)


def log_success(message: str):
    get_logger().success(message)