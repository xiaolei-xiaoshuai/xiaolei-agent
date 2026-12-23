#!/usr/bin/env python3
"""小雷版小龙虾 AI Agent - CLI 唯一入口实现

`cli/cli.py` 只是本文件的薄适配层（保留 `python cli/cli.py` / `-m cli.cli`
两种历史调用方式），所有参数解析、`-c/--continue`、日志初始化、插件启动
都只在这里维护一份。

新增: 支持命令行传参直接执行（非交互模式）
示例:
  python3 cli.py 搜索百度热搜
  python3 cli.py /run 搜索百度热搜
  python3 cli.py /automate open_app --app Safari
  python3 cli.py /feedback 5 完美
  python3 cli.py -c "接着上次的分析"
  python3 cli.py -c            # 续接全局最新未完成任务

注意：所有副作用代码（创建 CLI 实例、运行 asyncio、调用 sys.exit）都
守卫在 `main()` / `if __name__ == "__main__":` 之后。任何代码 `import cli`
都不会触发。
"""

import asyncio
import os
import shutil
import sys
from pathlib import Path

# 将项目根目录加入 path（path 操作是纯副作用，import 不影响）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ── Python 版本自检 (2026-10-26) ──────────────────────────────────────
# 现场根因: 用系统 `python3`(3.9.6) 跑本文件, 启动只丢一句
#   "加载提供商插件 bonsai 失败: unsupported operand type(s) for |"
# 之后每次 write_file 都报 "内部错误" —— 真正原因是最先 import 的
# omission_detector.py 用了 `str | None`(PEP 604, 3.10+), 3.9 直接 TypeError。
# 项目 pyproject 已声明 requires-python >=3.13; 与其让用户对着一串莫名工具失败,
# 不如启动时说清楚该用哪个解释器。
_MIN_PYTHON = (3, 10)


def _require_min_python(minimum: tuple = _MIN_PYTHON) -> None:
    """低于最低版本 → 打印可操作提示并 SystemExit(2)。"""
    if sys.version_info >= minimum:
        return
    cur = "%d.%d.%d" % tuple(sys.version_info[:3])
    want = "%d.%d" % minimum
    sys.stderr.write(
        f"❌ 当前 Python {cur} 太旧：本项目需要 {want}+（代码使用 `X | None` 类型语法，\n"
        f"   3.9 下会 TypeError，表现为 write_file 等工具报“内部错误”）。\n"
        f"   请用项目虚拟环境：  ./.venv/bin/python cli.py ...\n"
        f"   或显式指定版本：    python3.13 cli.py ...\n"
    )
    raise SystemExit(2)


# ── 脚本专属参数（不能漏进真实任务串）──
_SCRIPT_FLAGS = {
    "--log-file",
    "-l",
    "--no-console-log",
    "--dual-terminal",
    "-d",
    "--single-terminal",
    "-s",
    "--continue",
    "-c",
    "--confirm-tier",
    "--splash",
}
_VALUE_FLAGS = {"--log-file", "-l"}


def _parse_script_argv(argv):
    """拆出真实命令 + 日志参数（`--log-file x` 的值不能漏进命令串）。

    2026-10-22: 旧写法只按 token 前缀过滤, `--log-file /tmp/x.log` 的**值**
    会留在 `_extra_args` 里 → 任务变成 "分析 … /tmp/x.log"。
    2026-10-23: 根 cli.py 与 cli/cli.py 合并为本函数（单一来源）。
    """
    extra, log_file, no_console = [], "", False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _VALUE_FLAGS:
            if i + 1 < len(argv):
                log_file = argv[i + 1]
                i += 2
                continue
            i += 1
            continue
        if a.startswith("--log-file=") or a.startswith("-l="):
            log_file = a.split("=", 1)[1]
            i += 1
            continue
        # 确认档位 (2026-11-10): --confirm-tier 的值不能漏进任务串 (同 --log-file)。
        if a == "--confirm-tier":
            if i + 1 < len(argv):
                i += 2
            else:
                i += 1
            continue
        if a.startswith("--confirm-tier="):
            i += 1
            continue
        if a == "--no-console-log":
            no_console = True
            i += 1
            continue
        if a in _SCRIPT_FLAGS:
            i += 1
            continue
        extra.append(a)
        i += 1
    return extra, log_file, no_console


def _parse_extra_args(argv):
    """兼容旧测试/调用方：只返回真实命令参数。

    纯计算函数，无副作用。`--log-file x` 的值会被跳过。
    """
    return _parse_script_argv(argv)[0]


def _init_noninteractive_logging(log_file=None, no_console=False):
    """非交互分支的日志初始化（尊重显式参数 + AGENT_LOG_FILE env）。

    修复: 裸调 init_logger() 会清掉按 --log-file/-l/-d 建的 file handler,
    导致 INFO 日志(如压缩触发)全丢。此处尊重 env/参数覆盖。
    """
    from cli.logging_system import init_logger

    env_log = os.environ.get("AGENT_LOG_FILE") or ""
    env_console = os.environ.get("AGENT_ENABLE_CONSOLE_LOG", "true") != "false"
    init_logger(
        log_file=log_file or env_log or None,
        log_to_console=(not no_console) and env_console,
    )


def _has_continue_flag(argv) -> bool:
    """argv 里是否出现 `-c` / `--continue`（独立 token）。"""
    return any(a in ("--continue", "-c") for a in (argv or []))


def _extract_tier_arg(argv):
    """argv 里 `--confirm-tier` 的值 (两种写法: 独立 token 与 `=`)。

    2026-11-10 确认档位启动开关; 缺省返回 None → apply_launch 回落到
    env `XIAOLEI_CONFIRM_TIER` 再回落 0。纯计算, 无副作用。
    """
    argv = list(argv or [])
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--confirm-tier" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--confirm-tier="):
            return a.split("=", 1)[1]
        i += 1
    return None


_USAGE = """小雷版小龙虾 AI Agent — 用法

  python3 cli.py                     交互模式 (全屏 TUI, 输入框常驻底部)
  python3 cli.py <任务>              单命令模式, 跑完即退 (不经 TUI)
  python3 cli.py /run <任务>         显式命令模式
  python3 cli.py -c [任务]           续接上一次没做完的任务 (-c list 只看清单)
  python3 cli.py /feedback <评分> <说明>

常用参数
  -l, --log-file <路径>              日志文件
      --no-console-log               不在终端输出日志
      --splash                       强制显示启动欢迎画面 (默认显示; 用 XIAOLEI_SHOW_SPLASH=0 关闭)
  -d/--dual-terminal, -s/--single-terminal
                                     双终端 (tmux) / 单终端
      --confirm-tier <0|1|2>         确认档位 (0 严格 / 1 仅危险 / 2 全自动,
                                     也可 strict/lite/auto); 仅会话内有效,
                                     危险地板 (sudo/rm -rf/敏感路径/local 出墙) 仍弹

环境开关
  XIAOLEI_SHOW_SPLASH=0              关闭启动欢迎画面 (默认显示; =1 也强制显示)
  XIAOLEI_TUI=0                      关掉全屏 TUI, 回到内联输入行
  XIAOLEI_TUI_MOUSE=0                关掉鼠标上报 (可正常拖选文本, 滚轮退化)
  XIAOLEI_SPINNER=0                  关掉"思考中"动画 (底栏仍显示 ⏳ 状态)
  XIAOLEI_CONFIRM_TIER=0|1|2        确认档位 (无 --confirm-tier 参数时的回落)

注意: 参数必须能被识别, 否则会被当成任务交给模型 —— 例如 `-h` 若不拦,
任务就变成了字符串 "-h"。"""


def _print_usage() -> None:
    print(_USAGE)


def _should_run_noninteractive(extra_args, want_continue: bool) -> bool:
    """有任务要执行，或只有 `-c`（续接全局最新断点）→ 非交互。"""
    return bool(extra_args) or bool(want_continue)


def _pick_unfinished(goals):
    """菜单选择器: 列出未完成任务, 读用户输入的编号 (回车=1, q=放弃)。

    只读取一个整数, 不做花式 UI —— 与 confirm_continuation 的"确认拍"同一层
    (都是 argv -c 路径上唯一的人工裁决点)。
    """
    try:
        print(_menu_text(goals))
        raw = input("要接哪个? 输入编号 (回车=1, q=放弃): ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if raw.lower() in ("q", "quit", "exit"):
        return None
    if not raw:
        return goals[0]
    try:
        idx = int(raw)
    except ValueError:
        print(f"  无效输入 {raw!r}, 按放弃处理。")
        return None
    if not (1 <= idx <= len(goals)):
        print(f"  编号超范围 (1-{len(goals)}), 按放弃处理。")
        return None
    return goals[idx - 1]


def _menu_text(goals):
    from core.memory.task_continuation import format_unfinished_menu

    return format_unfinished_menu(goals)


def _resolve_continuation(extra_args):
    """`-c [task]` 的非交互裁决；返回 (cmd_str, found)。

    多个未完成 + 没指定具体任务时: 交互 TTY → 列菜单让用户选; 非 TTY → 不猜,
    返回 not found, 由调用方打印菜单并提示用 `-c <编号>` 重跑。
    """
    from cli.handlers.session_handler import _is_interactive
    from core.memory.task_continuation import (
        list_unfinished,
        needs_choice,
        resolve_cli_continuation,
    )

    _extra_args = list(extra_args or [])
    chooser = (
        _pick_unfinished if (_is_interactive() and needs_choice(_extra_args)) else None
    )
    return resolve_cli_continuation(_extra_args, chooser=chooser)


def _print_unfinished_list(extra_args):
    """`-c list`：只列未完成任务，不续接、不执行。返回 True 表示已处理。"""
    from core.memory.task_continuation import is_list_request, render_unfinished_list

    if not is_list_request(extra_args):
        return False
    print(render_unfinished_list())
    return True


def _print_choice_required(extra_args):
    """非交互 + 多个未完成: 打印菜单, 告诉用户用编号指定。"""
    from core.memory.task_continuation import list_unfinished, needs_choice

    if not needs_choice(extra_args):
        return False
    goals = list_unfinished()
    print(_menu_text(goals))
    print(
        f"有 {len(goals)} 个没做完的任务，请用 `-c <编号>` 指定要接哪个"
        "（例如 `python cli.py -c 2`）。"
    )
    return True


async def _prepare_runtime():
    """插件系统启动通电 + 连接插件声明的 MCP server（失败不阻塞 CLI）。"""
    try:
        # P0-2: 先灌入凭据 dotenv，让 env 门控插件 (github_mcp 等) 在 register()
        # 时能读到 token。必须严格在 boot_plugin_layer 之前。
        from core.engine.dotenv_loader import load_credential_env

        load_credential_env(project_env=Path(__file__).resolve().parent / ".env")
        # P0-1: 新系统 activate_all + 门控 + 并入 V2
        from core.mcp.plugin_bridge import (
            connect_all_plugin_mcp_servers,
            connect_automation_mcp_servers,
        )
        from core.plugin_registry import boot_plugin_layer

        await boot_plugin_layer()
        await connect_all_plugin_mcp_servers()
        # 2026-12-02 Phase 1: .mcp.json 的 computer/agent-browser 接入生产客户端
        await connect_automation_mcp_servers()
    except Exception as _e:
        # 2026-11-18: 原来 `except: pass` 全静默 — 10:32 现场交互路径漏灌
        # dotenv 导致 github_mcp 缺席时，非交互路径同类故障也查无痕迹。
        # 失败仍不阻塞 CLI，但必须留一句人话 (env 门控插件缺席的最常见根因)。
        import sys as _sys

        _sys.stderr.write(
            f"⚠️ 插件/MCP 启动通电失败（继续运行，env 门控插件如 github_mcp 可能缺席）: {_e!r}\n"
        )


async def _exec_argv(cli, cmd_str: str, extra_args, want_continue: bool):
    """执行 argv 中的单条命令（/feedback 特例化处理，其他走统一 command_parser）。"""
    if want_continue and _print_unfinished_list(extra_args):
        return  # `-c list`: 只列不接, 到此为止
    if want_continue:
        from cli.handlers.session_handler import (
            _is_interactive,
            confirm_continuation,
        )

        if _is_interactive():
            # 2026-10-07 根因: 续接静默执行无确认拍 — 交互 TTY 先拍板再挂
            # <任务接续> 块。非 TTY 在上层已经静默裁决，保持旧行为。
            ok = await confirm_continuation(
                "检测到未完成任务，是否续接上次？", default=True
            )
            if ok is True:
                cmd_str, found = _resolve_continuation(extra_args)
                if not found:
                    if _print_choice_required(extra_args):
                        return
                    if extra_args:
                        print("没有与当前任务匹配的未完成断点，按新任务执行。")
                    else:
                        print("没有可续接的未完成任务 (goals/ 下无未完成快照)。")
                        return
            elif extra_args:
                cmd_str = " ".join(extra_args)
            else:
                print("已取消续接。")
                return

    # 方案C: /feedback 命令直接识别（不走 command_parser）
    if cmd_str.strip().lower().startswith("/feedback"):
        await cli.chat_handler.handle_feedback(cmd_str)
        return
    # / 开头走命令解析
    if cmd_str.startswith("/"):
        parsed = cli.command_parser.parse(cmd_str)
        await cli.handle_command(parsed)
    else:
        # 自然语言走智能请求
        await cli.chat_handler.handle_smart_request(cmd_str)


async def _run_noninteractive_async(extra_args, log_file, no_console, want_continue):
    """非交互模式：同一事件循环内完成插件启动 → 续接裁决 → 执行。"""
    from cli.enhanced_cli import EnhancedCLI

    _init_noninteractive_logging(log_file, no_console)
    await _prepare_runtime()

    cli = EnhancedCLI()
    cli._init_session()
    # 单命令模式标志 (2026-10-30): /agent enter 据此只铺流水快照、不进轮询
    # 跟随 —— 非交互跑完即退, 轮询会卡到看门狗超时。
    cli.noninteractive = True

    cmd_str = " ".join(extra_args)
    if want_continue and _print_unfinished_list(extra_args):
        return 0  # `-c list`: 只列不接, 不建会话也不跑模型
    if want_continue:
        from cli.handlers.session_handler import _is_interactive

        if not _is_interactive():
            cmd_str, found = _resolve_continuation(extra_args)
            if not found:
                if _print_choice_required(extra_args):
                    return 0
                if extra_args:
                    print("没有与当前任务匹配的未完成断点，按新任务执行。")
                else:
                    print("没有可续接的未完成任务 (goals/ 下无未完成快照)。")
                    return 0

    await _exec_argv(cli, cmd_str, extra_args, want_continue)
    return 0


def _run_interactive():
    """交互模式：启动 REPL。"""
    from cli.enhanced_cli import main as repl_main
    from cli.enhanced_cli import parse_args, setup_dual_terminal

    args = parse_args()
    if args.dual_terminal and shutil.which("tmux"):
        if setup_dual_terminal():
            return 0

    asyncio.run(
        repl_main(
            log_file=args.log_file,
            log_to_console=not args.no_console_log,
            show_splash=args.show_splash,
        )
    )
    return 0


def _guard_cwd() -> str:
    """启动守卫: cwd 已失效时切到可用目录并说清楚 (2026-11-11 现场)。

    根因: shell 停在已删除/已移动/外接盘重挂载前的目录时, `os.getcwd()` 抛
    FileNotFoundError。下游任何 "相对路径 → 工作区" 推导都会炸, 首当其冲是
    插件激活 (webserver_mcp 加载失败) 与 MCP 根目录判定 → filesystem MCP 静默缺席。
    与其让每个组件各写一遍 try/except, 不如启动第一步把 cwd 修好。

    Returns:
        切换后的目录; 未切换返回 ""。
    """
    try:
        from core.paths import ensure_usable_cwd

        new_dir = ensure_usable_cwd()
    except Exception:
        return ""
    if new_dir:
        sys.stderr.write(
            f"⚠️ 当前工作目录已不存在（被删除 / 移动 / 外接盘重新挂载），"
            f"已切换到 {new_dir}\n"
            f"   如需在原目录工作：先 cd 到有效路径，再重启 xiaolei。\n"
        )
    return new_dir


def main():
    """CLI 入口（带 if __name__ == "__main__": 守卫）。

    模式选择：
    1. 有 extra args（命令参数）或 `-c/--continue` → 非交互：执行后退出
    2. 否则 → 交互模式：启动 REPL
    """
    # 3.9 下继续跑只会得到一串"内部错误", 启动即拦。
    _require_min_python()
    # 2026-11-11: cwd 失效早于一切副作用 (日志/插件/MCP 都依赖它)。
    _guard_cwd()
    argv = list(sys.argv[1:])

    # 2026-10-30: `-h/--help` 必须先拦住。旧行为是"参数不认识就当任务",
    # 于是 `python3 cli.py -h` 会把字符串 "-h" 交给模型去分析 (实测踩过)。
    if any(a in ("-h", "--help") for a in argv):
        _print_usage()
        return 0

    extra_args, log_file, no_console = _parse_script_argv(argv)
    want_continue = _has_continue_flag(argv)

    # 确认档位启动开关 (2026-11-10): --confirm-tier 参数 > env > 0。
    # 在 dispatch 前通电, 交互/非交互两条路都用同一档位。
    try:
        from cli import confirm_tier

        confirm_tier.apply_launch(_extract_tier_arg(argv), os.environ)
    except Exception:
        pass

    try:
        if not _should_run_noninteractive(extra_args, want_continue):
            return _run_interactive()
        return asyncio.run(
            _run_noninteractive_async(extra_args, log_file, no_console, want_continue)
        )
    except KeyboardInterrupt:
        # 单命令模式跑到一半 ctrl+c: 给一句人话, 不要 asyncio 的
        # "RuntimeError: Event loop is closed" 堆栈糊屏。
        sys.stderr.write("\n⏹ 已中断\n")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
