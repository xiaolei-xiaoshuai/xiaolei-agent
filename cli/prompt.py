"""Rich 样式化提示符 — 替代裸 input()

用法:
    from cli.prompt import get_styled_input, get_chat_input
    user_input = get_styled_input(cli_instance)
"""

from typing import TYPE_CHECKING, Optional

from rich.text import Text
from rich.panel import Panel

from cli.colors import _console, CLAUDE, SUCCESS, ERROR, WARNING, SUBTLE, INACTIVE, BOLD

if TYPE_CHECKING:
    from cli.enhanced_cli import EnhancedCLI


def build_context_tags(cli_instance: "EnhancedCLI") -> str:
    """构建提示符前的上下文标签（session / CHAT / DBG / MCP）— Rich 标记版。

    仅供 Rich 渲染路径 (get_styled_input / get_chat_input / status_bar)。
    pt_app 路径用 build_context_tags_plain (纯文本, 无 Rich 标签)。
    """
    tags = []

    # 会话 ID（完整显示 — 2026-12-19: 旧 [:6] 前缀截断让底栏「显示不全」, 会话 sid 恒为 8 位 hex, 全显不占宽）
    if cli_instance.session_id:
        tags.append(f"[{INACTIVE}]{cli_instance.session_id}[/{INACTIVE}]")

    # 聊天模式
    if getattr(cli_instance, "chat_mode", False):
        tags.append(f"[{WARNING}]CHAT[/{WARNING}]")

    # 调试模式
    if getattr(cli_instance, "debug_mode", False):
        tags.append(f"[{ERROR}]DBG[/{ERROR}]")

    # MCP 连接
    if getattr(cli_instance, "current_mcp_server", None):
        tags.append(f"[{SUCCESS}]MCP[/{SUCCESS}]")

    if tags:
        return " ".join(tags) + " "
    return ""


def build_context_tags_plain(cli_instance: "EnhancedCLI") -> str:
    """纯文本上下文标签 (无 Rich 标记) — 供 prompt_toolkit 路径使用。

    pt_app 自己用 Style 上色, 不能混入 Rich [rgb(...)] 标签
    (两套标记语言, 混用会原样打印标签文本)。
    """
    tags = []
    if cli_instance.session_id:
        tags.append(cli_instance.session_id)
    if getattr(cli_instance, "chat_mode", False):
        tags.append("CHAT")
    if getattr(cli_instance, "debug_mode", False):
        tags.append("DBG")
    if getattr(cli_instance, "current_mcp_server", None):
        tags.append("MCP")
    return " ".join(tags) + " " if tags else ""


def get_styled_input(cli_instance: "EnhancedCLI", prompt_text: str = "❯ xiaolei",
                     *, raise_on_eof: bool = False) -> str:
    """获取用户输入 — Rich 样式化提示符 + 上下文标签

    使用 _console.input() 渲染 Rich 标记，底层仍是 input()，
    所以 readline 的 Tab 补全依然有效。

    Args:
        raise_on_eof: True = 输入流结束 (C-d / 管道读完) 时**抛 EOFError**;
                      False(默认, 兼容旧调用) = 吞掉并返回 ""。

    为什么要这个开关 (2026-10-20 真机实测): input() 在 EOF 抛 EOFError, 旧实现
    吞成 "" —— 与"用户敲了个空回车"完全一样, 而 REPL 里 `if not user_input:
    continue` 于是**在 EOF 上无限空转**: 60 秒打出 50 万个提示符, 进程烧 CPU 不退出。
    """
    prefix = build_context_tags(cli_instance)
    full_prompt = f"{prefix}[bold {CLAUDE}]{prompt_text}[/bold {CLAUDE}]"

    try:
        return _console.input(full_prompt).strip()
    except EOFError:
        if raise_on_eof:
            raise
        return ""
    except KeyboardInterrupt:
        return ""


def get_chat_input(cli_instance: "EnhancedCLI") -> str:
    """聊天模式输入 — 绿色 'You:' 提示符

    EOF (C-d / 输入流结束) 时**顺手关掉聊天模式**: 聊天模式循环是
    `while cli.chat_mode: if not user_input: continue` (在 cli/handlers/chat_handler.py),
    光返回 "" 会在 EOF 上永远空转 —— 那里不是本模块能改的地方, 所以在这里收口。
    """
    prefix = build_context_tags(cli_instance)
    full_prompt = f"{prefix}[bold {SUCCESS}]You:[/bold {SUCCESS}] "
    try:
        return _console.input(full_prompt).strip()
    except EOFError:
        if getattr(cli_instance, "chat_mode", False):
            cli_instance.chat_mode = False
        return ""
    except KeyboardInterrupt:
        return ""
