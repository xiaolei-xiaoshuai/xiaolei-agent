"""分组轮播命令面板 — 对标 hermes CLI 的 `/` 弹出分组面板

输入 `/`(回车) 或 `/cmds` 时弹出: 命令按分组排布, 左右 < > 轮播翻页。
`CATEGORY_GROUPS` 是"命令属于哪个分组"的唯一权威来源, /help 也读它
(对齐"一个判断只应有一个归属路径"铁律)。

用法:
    from cli.command_panel import render_panel_carousel
    render_panel_carousel(help_map, interactive=True)   # 输入 / 或 /cmds
"""

import os
import sys
import termios
import tty

from rich.console import Console as RichConsole, Group
from rich.panel import Panel
from rich.table import Table
from rich.columns import Columns

from cli.colors import CLAUDE, SUBTLE, INACTIVE, BOLD

# ── 唯一权威分组配置 (命令 → 分组) ─────────────────────────────────────
# /help、/cmds、裸 / 面板共用。新增命令分组时改这里一处。
CATEGORY_GROUPS = [
    # 🤖 子代理 — 用独立 profile 派生任务执行
    ("🧬 子代理",     ["/task", "/explore", "/analyze", "/build"]),
    # 🔗 多Agent编排 — JS 脚本 / 智能路由 / DAG
    ("🔗 编排",       ["/orchestrate", "/smart", "/agents", "/workflows"]),
    # 📋 核心任务
    ("📋 Core",       ["/run", "/chat"]),
    # 🎯 外层循环 (Outer Loop): /goal 一次性自检 · /loop 事件/触发型（可续接+可触发）
    # 2026-11-25 补登：两命令 11-22 已在 CommandParser.COMMAND_MAP/COMMAND_HELP，
    # 但漏进面板分组 → ⌘K 命令面板搜不到 /goal /loop（/help 也只按分组列）。
    ("🎯 外层循环",    ["/goal", "/loop"]),
    # 📊 分析采集
    ("📊 Analysis",   ["/review", "/scrape"]),
    # 🤖 自动化
    ("🤖 Automation", ["/automate"]),
    # ⚙️ 系统配置
    ("⚙️ System",     ["/status", "/config", "/qa", "/mcp", "/tools", "/plugin", "/model"]),
    # 🎮 工具&游戏
    ("🎮 Tools",      ["/agent", "/game", "/fun", "/art"]),
    # 🔄 会话管理
    ("🔄 Session",    ["/help", "/cmds", "/history", "/clear", "/debug",
                      "/think", "/reset", "/quit"]),
    # 📦 上下文记忆
    ("📦 Context",    ["/save", "/compress", "/undo", "/title",
                      "/memory", "/ledger", "/continue",
                      "/sessions", "/recall", "/profile", "/limits",
                      "/skill", "/mode", "/show"]),
]

# 每页显示几个分组 (超出则左右轮播)
_GROUPS_PER_PAGE = 3


def get_category_groups():
    """返回权威分组配置 (供 /help 复用)"""
    groups = list(CATEGORY_GROUPS)
    # P0-1 CLI 补全: 插件注册的 cli 子命令动态并入 /help 分组 (单一来源, /cmds 面板同步)
    try:
        from core.plugin_registry import get_cli_plugin_commands
        _plugin_cmds = sorted(get_cli_plugin_commands().keys())
        if _plugin_cmds:
            groups.append(("🔌 Plugins", [f"/{n}" for n in _plugin_cmds]))
    except Exception:
        pass
    return groups


def num_pages() -> int:
    per = _GROUPS_PER_PAGE
    return max(1, (len(CATEGORY_GROUPS) + per - 1) // per)


def _page_groups(page_idx: int):
    start = page_idx * _GROUPS_PER_PAGE
    return CATEGORY_GROUPS[start:start + _GROUPS_PER_PAGE]


def build_group_table(cat_name: str, cmds: list, help_map: dict) -> Panel:
    table = Table(show_header=False, box=None, padding=(0, 2, 0, 0))
    table.add_column("Cmd", style=f"bold {CLAUDE}", no_wrap=True)
    table.add_column("Desc", style="white")
    for cmd in cmds:
        desc = help_map.get(cmd, "")
        table.add_row(cmd, desc)
    return Panel(
        table,
        title=f"[bold]{cat_name}[/bold]",
        border_style=SUBTLE,
        padding=(1, 2),
    )


def _page_renderable(page_idx: int, help_map: dict) -> Panel:
    """渲染某一页 + 左右 < > 轮播指示条"""
    n = num_pages()
    page_idx = max(0, min(page_idx, n - 1))
    groups = _page_groups(page_idx)

    panels = [build_group_table(name, cmds, help_map) for name, cmds in groups]
    stack = Group(*panels)

    left = "‹" if page_idx > 0 else " "
    right = "›" if page_idx < n - 1 else " "
    carousel = f"{left}   第 {page_idx + 1} / {n} 组   {right}"

    return Panel(
        stack,
        title=f"[bold {CLAUDE}]🦞 xiaolei 命令面板[/bold {CLAUDE}]",
        subtitle=f"[{INACTIVE}]{carousel}  ·  ← → 翻页 · q 关闭[/{INACTIVE}]",
        border_style=CLAUDE,
        padding=(1, 2),
    )


# ── 交互方向键 (macOS libedit + termios, 全 try/except 守卫) ─────────
def _read_one_key() -> str:
    """读一次按键, 返回 'left'/'right'/'quit'/'enter'/'none'"""
    if not sys.stdin.isatty():
        return "none"
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        ch = sys.stdin.read(1)
        if ch in ("q", "Q", "\x03"):
            return "quit"
        if ch in ("\n", "\r", "\x1b"):
            # 回车=关闭; ESC 开头可能是方向键, 再读
            nxt = sys.stdin.read(1)
            if nxt in ("[", "O"):
                arrow = sys.stdin.read(1)
                if arrow == "D":
                    return "left"
                if arrow == "C":
                    return "right"
            return "enter"
        return "none"
    except Exception:
        return "none"
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except Exception:
            pass


def render_panel_carousel(help_map: dict, interactive: bool = True,
                          start_page: int = 0) -> int:
    """弹出分组轮播面板。interactive 时用方向键翻页, 直到 q/回车关闭。
    返回关闭时的页码 (供需要方), 普通调用忽略即可。"""
    rc = RichConsole()
    page = start_page
    while True:
        rc.clear()
        rc.print(_page_renderable(page, help_map))
        if not interactive:
            return page
        key = _read_one_key()
        if key == "left":
            page = max(0, page - 1)
            continue
        if key == "right":
            page = min(num_pages() - 1, page + 1)
            continue
        # quit / enter / none(非 tty 读不到) → 关闭
        return page
