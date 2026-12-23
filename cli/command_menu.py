"""裸 / 交互菜单 + 回填 — 复用 /plugin 同款 curses 引擎, 不自造 termios

交互流 (对标 hermes):
    1. 输入裸 / (回车) → 弹 curses 可过滤命令菜单
       (↑↓ 上下移动光标, / 打字即时过滤, ENTER 选中, ESC 取消)
       —— 引擎与 /plugin、/model 共用 cli.curses_ui (已验证上下键可用)
    2. 选中某命令 (如 /plugin) → **不执行**, 回填到输入框
    3. 提示符变成 "❯ xiaolei /plugin ", 光标在后, 继续打参数, ENTER 提交

关键: 用 curses_single_select 而非手搓 termios 读键 (后者 ESC 方向键解码
在真终端失灵, 是上一版"只能展示不能移动"的根因)。
"""

from typing import List, Optional

from cli.colors import CLAUDE, _console, print_warning

# 菜单一屏条数由 curses 引擎按终端高度自适应, 这里只控显示文本长度
_DESC_LEN = 40


def _menu_items(cli) -> List[str]:
    """命令 + 描述 拼成显示/过滤源 (可按名字或描述过滤)"""
    commands = list(cli.command_parser.COMMAND_MAP.keys())
    help_map = cli.command_parser.COMMAND_HELP
    items = []
    for cmd in commands:
        desc = (help_map.get(cmd, "") or "").replace("\n", " ")
        if desc:
            items.append(f"{cmd}  {desc[:_DESC_LEN]}")
        else:
            items.append(cmd)
    return items


def _pick_command(cli) -> Optional[str]:
    """弹 curses 单选菜单 (上下移动 + / 过滤), 返回选中的命令名 (不带尾空格);
    取消/非 TTY 返回 None。复用 cli.curses_ui.curses_single_select。"""
    import sys
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    from cli.curses_ui import curses_single_select

    items = _menu_items(cli)
    commands = list(cli.command_parser.COMMAND_MAP.keys())
    try:
        idx = curses_single_select(
            "🦞 命令 — ↑↓ 移动 · / 过滤 · ENTER 选中 · ESC 取消",
            items,
            default_index=0,
            searchable=True,          # ← / 打字即时过滤
            cancel_label="✗ 取消",
        )
    except Exception as e:
        print_warning(f"curses 菜单不可用 ({e}), 降级为编号输入")
        return None
    if idx is None or idx >= len(commands):
        return None
    return commands[idx]


def _backfill(cli, command: str) -> Optional[str]:
    """把选中的命令回填进输入框: 提示符已带命令, 光标在后, 继续打参数。
    用普通 input() (非手搓 termios), 退格/编辑/回车都正常。返回完整命令串。"""
    try:
        user_rest = input(f"❯ {command} ")
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    user_rest = (user_rest or "").strip()
    # 有空格才拼: "/plugin" + "list" -> "/plugin list"; 无参数则原样 "/plugin"
    return f"{command} {user_rest}" if user_rest else command


def handle_bare_slash(cli) -> Optional[str]:
    """裸 / 的完整交互: curses 菜单选中 → 回填输入框打参数 → 返回可执行命令串。
    任一步取消返回 None (不执行, 回到提示符)。"""
    command = _pick_command(cli)
    if not command:
        return None
    return _backfill(cli, command)
