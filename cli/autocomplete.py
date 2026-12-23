"""命令自动补全 — 基于 readline 的 Tab 补全

包装 readline，从 CommandParser 动态获取命令列表。
在用户按 Tab 时显示匹配候选项及命令描述。
"""

import os
import readline
from pathlib import Path
from typing import List, Dict, Optional, Callable

from cli.colors import _console, CLAUDE, SUBTLE, INACTIVE, SUCCESS


# ── 历史文件路径 (O3 收尾: 并入 ~/.xiaolei 单一状态目录) ─────────────────────
from core.paths import state_dir

HISTORY_FILE = str(state_dir() / "cli_history.txt")


def _migrate_legacy_history_file() -> None:
    """旧位置 ~/.xiaolei_history 一次性迁移到新位置 (幂等: 新位已存在则跳过)"""
    new = Path(HISTORY_FILE)
    if new.exists():
        return
    legacy = Path.home() / ".xiaolei_history"
    if legacy.is_file():
        try:
            legacy.rename(new)
        except OSError:
            pass  # 迁移失败不阻塞 REPL, 旧文件继续可读


class Completer:
    """Readline Tab 补全器

    用法:
        completer = Completer(get_commands_fn, get_help_fn)
        completer.install()
        # ... main loop ...
        completer.save_history()

    get_commands_fn 返回命令列表 (如 ["/help", "/run"])
    get_help_fn 返回 {命令: 描述} 字典
    """

    def __init__(
        self,
        get_commands_fn: Callable[[], List[str]],
        get_help_fn: Callable[[], Dict[str, str]],
    ):
        self._get_commands = get_commands_fn
        self._get_help = get_help_fn
        self._matches: List[str] = []

    @property
    def commands(self) -> List[str]:
        """获取命令列表"""
        return self._get_commands()

    @property
    def help_map(self) -> Dict[str, str]:
        """获取命令帮助映射"""
        return self._get_help()

    # ── 公共 API ──────────────────────────────────────────────────────────

    def install(self):
        """安装到 readline（在主循环启动时调用一次）"""
        readline.set_completer(self._complete)
        readline.parse_and_bind("tab: complete")
        readline.set_completer_delims(" \t\n;")

        # 一次性迁移旧位置历史文件 (幂等)
        _migrate_legacy_history_file()
        # 加载历史文件
        try:
            readline.read_history_file(HISTORY_FILE)
        except (FileNotFoundError, PermissionError, OSError):
            pass

        # 绑定补全显示钩子（Tab 时打印候选项）
        try:
            readline.set_completion_display_matches_hook(self._display_matches)
        except AttributeError:
            # macOS libedit 不支持此钩子，忽略
            pass

    def save_history(self):
        """保存命令历史到文件"""
        try:
            readline.write_history_file(HISTORY_FILE)
        except Exception:
            pass

    def uninstall(self):
        """卸载 readline 补全 (prompt_toolkit 接管终端前调, 防双读终端冲突)。

        readline/libedit 是进程级全局状态, 无法真正"卸载", 只能清掉
        completer 钩子 — prompt_toolkit 切 raw mode 后自己管按键,
        残留的 tab 绑定不再被触发 (input() 不再被调用)。
        """
        try:
            readline.set_completer(None)
        except Exception:
            pass
        self.uninstalled = True

    def get_suggestions(self, text: str, n: int = 3) -> List[str]:
        """模糊匹配：针对不认识的命令返回最接近的建议"""
        if not text.startswith("/"):
            return []
        from difflib import get_close_matches

        return get_close_matches(text, self._get_commands(), n=n, cutoff=0.3)

    # ── readline 回调 ─────────────────────────────────────────────────────

    def _complete(self, text: str, state: int) -> Optional[str]:
        """readline 补全回调 — 每次按键 Tab 触发"""
        if state == 0:
            commands = self._get_commands()
            self._matches = [cmd for cmd in commands if cmd.startswith(text)]
        if state < len(self._matches):
            return self._matches[state]
        return None

    def _display_matches(self, substitution: str, matches: List[str],
                         longest_match_length: int):
        """补全候选项显示钩子 — 在提示符下方打印匹配项"""
        help_map = self._get_help()
        count = len(matches)
        show = matches[:10]

        lines = []
        for cmd in show:
            desc = help_map.get(cmd, "")
            if desc:
                lines.append(f"  [{CLAUDE}]{cmd:<16}[/] [{INACTIVE}]{desc}[/]")
            else:
                lines.append(f"  [{CLAUDE}]{cmd}[/]")

        if count > 10:
            lines.append(f"  [{SUBTLE}]... 以及 {count - 10} 个更多匹配[/]")

        _console.print("\n".join(lines))
