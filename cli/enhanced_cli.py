#!/usr/bin/env python3
"""小雷版小龙虾 AI Agent - 命令行接口 (增强版)

EnhancedCLI 被拆分为 4 个 handler 模块，本文件仅保留:
  - _pre_init_logger() / 模块级初始化
  - EnhancedCLI: 命令路由 + 共享辅助方法
  - main() / parse_args() / is_in_tmux() / setup_dual_terminal()

Handler 模块位于 cli/handlers/:
  - chat_handler.py     — /run /analyze /scrape /automate /chat /orchestrate /smart /workflows
  - mcp_handler.py      — /mcp 所有子命令
  - task_handler.py     — /game /fun /art /agent /review /config /plugin
  - utility_handler.py  — /help /tools /show /quit /clear /history /debug /think /reset /status /test
  - thinking_decorator.py — @with_thinking() 装饰器
"""

import argparse
import asyncio
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

from cli.handlers.btw_handler import handle_btw as _btw_handle_btw

# 添加项目根目录到 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ── 预初始化日志系统（必须在导入其他模块之前） ──
def _pre_init_logger():
    """预初始化日志系统 - 在导入其他模块之前"""
    # ── Python 3.13 asyncio subprocess bugfix ──
    import sys as _sys

    if _sys.version_info >= (3, 13):
        try:
            import asyncio.base_subprocess as _asp

            _orig = _asp.BaseSubprocessTransport._try_finish

            def _patched_try_finish(self):
                try:
                    _orig(self)
                except asyncio.InvalidStateError:
                    pass

            _asp.BaseSubprocessTransport._try_finish = _patched_try_finish
        except Exception:
            pass

    # ── 先过滤已知噪音 ──
    import warnings

    warnings.filterwarnings("ignore", message="pkg_resources is deprecated")
    warnings.filterwarnings("ignore", message="Number of requested results")
    os.environ["CHROMADB_TELEMETRY_DISABLED"] = "1"
    logging.getLogger("jieba").setLevel(logging.ERROR)
    # ponytail: suppress jieba's sys.stderr model-building messages
    import io as _io
    import os as _os

    _jieba_stderr = sys.stderr
    sys.stderr = _io.StringIO()
    try:
        import jieba

        jieba.setLogLevel(60)  # suppress all jieba logging
    except Exception:
        pass
    finally:
        sys.stderr = _jieba_stderr
    logging.getLogger("chromadb").setLevel(logging.ERROR)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("core.search.keyword_extractor").setLevel(logging.ERROR)

    # ── 快速解析命令行参数中的日志相关选项 ──
    log_file = None
    no_console_log = False

    in_tmux = os.environ.get("TMUX") is not None

    for i, arg in enumerate(sys.argv):
        if arg in ("--log-file", "-l") and i + 1 < len(sys.argv):
            log_file = sys.argv[i + 1]
        elif arg.startswith("--log-file="):
            # 修复 (2026-10-06): --log-file=foo 等号形式此前不被识别
            log_file = arg.split("=", 1)[1]
        elif arg == "--no-console-log":
            no_console_log = True
        elif arg in ("--dual-terminal", "-d"):
            script_dir = Path(__file__).parent
            log_file = str(script_dir / "logs" / "agent.log")
            no_console_log = True

    if in_tmux and not log_file:
        script_dir = Path(__file__).parent
        log_file = str(script_dir / "logs" / "agent.log")
        no_console_log = True

    if log_file:
        os.environ["AGENT_LOG_FILE"] = log_file
    if no_console_log:
        os.environ["AGENT_ENABLE_CONSOLE_LOG"] = "false"

    from cli.logging_system import init_logger

    init_logger(log_file=log_file or "", log_to_console=not no_console_log)


_pre_init_logger()

# ── CLI 模块导入 (noqa: E402 — 必须在 _pre_init_logger() 之后) ──
from cli.colors import (  # noqa: E402
    CliColors,
    print_chat_bubble,
    print_color,
    print_error,
    print_success,
    print_warning,
)
from cli.command_parser import (  # noqa: E402
    CommandType,
    ParsedCommand,
    get_command_parser,
)

# ── Handler 模块 ──
from cli.handlers.chat_handler import ChatHandler, _is_mock_text  # noqa: E402
from cli.handlers.checkpoint_handler import handle_checkpoint  # noqa: E402
from cli.handlers.loop_handler import handle_add, handle_loop  # noqa: E402
from cli.handlers.mcp_handler import McpHandler  # noqa: E402
from cli.handlers.schedule_handler import handle_schedule  # noqa: E402
from cli.handlers.session_handler import SessionHandler  # noqa: E402
from cli.handlers.task_handler import TaskHandler  # noqa: E402
from cli.handlers.utility_handler import UtilityHandler  # noqa: E402
from cli.handlers.webhook_handler import handle_webhook  # noqa: E402
from cli.logging_system import (  # noqa: E402
    log_error,
    log_info,
    log_success,
    log_warning,
)
from cli.prompt import get_chat_input  # noqa: E402
from cli.thinking_engine import (  # noqa: E402
    get_thinking_engine,
    set_thinking_enabled,
    think_analyze,
    think_complete,
    think_log,
    think_plan,
    think_start,
    think_step,
    think_summarize,
)

# 核心服务（延迟导入）
CLARIFICATION_SERVICE = None
PERMISSION_SERVICE = None
FORKED_AGENT_SERVICE = None


def _import_core_services():
    """延迟导入核心服务 — 静默导入，不输出到终端"""
    global CLARIFICATION_SERVICE, PERMISSION_SERVICE, FORKED_AGENT_SERVICE

    try:
        from cli.clarification_service import get_clarification_service

        CLARIFICATION_SERVICE = get_clarification_service()
    except Exception as e:
        log_error(f"反问服务导入失败: {e}")

    # 2026-10-07 P0 并发契约: core 保持 UI-free, 询问回调只在 CLI 层注入;
    # 回调体内惰性 import (非 TTY 直接放行 None = 无法询问)
    # C7 8122症状#4: 弹窗 preview 全量 dump 刷屏 — 在 CLI 侧折叠成摘要 (core 保持 UI-free)
    def _collapse_preview(pv) -> dict:
        """权限弹窗 preview 折叠: diff → "+N/-M 行"; command → 前 80 字; url → 原文;
        其它 → 前 200 字 + 截断标记。保持 {"kind","text"} 格式, confirm_permission 不变。"""
        if not pv:
            return pv
        if isinstance(pv, dict):
            kind = str(pv.get("kind") or "")
            text = str(pv.get("text") or "")
        else:
            kind, text = "", str(pv)
        if kind == "diff":
            # unified diff 摘要 + 有界正文 (2026-11-10 对齐 OpenCode 权限弹窗的
            # diff 呈现): 第一行 "+N/-M 行 (path)" 统计, 其后保留前 12 行 diff
            # 正文 (增删着色由 popups._style_diff_line 在渲染层做), 超出打截断
            # 标记 — C7 全量 dump 刷屏防线仍然成立 (正文有界, 不再是全量)。
            adds = sum(
                1
                for ln in text.splitlines()
                if ln.startswith("+") and not ln.startswith("+++")
            )
            dels = sum(
                1
                for ln in text.splitlines()
                if ln.startswith("-") and not ln.startswith("---")
            )
            # 取 diff 头部的 path (fromfile/tofile)
            path = ""
            for ln in text.splitlines()[:4]:
                if ln.startswith("+++ ") or ln.startswith("--- "):
                    path = ln.split(" ", 1)[1].split("\t")[0]
                    break
            summary = f"+{adds}/-{dels} 行" + (f"  ({path})" if path else "")
            all_lines = text.splitlines()
            body_max = (
                10  # 留 2 行位给摘要行 + 截断标记, 合计不超 popups.PREVIEW_MAX_LINES=12
            )
            body = all_lines[:body_max]
            out = [summary] + body
            if len(all_lines) > body_max:
                out.append(f"… (另有 {len(all_lines) - body_max} 行)")
            return {"kind": kind, "text": "\n".join(out)}
        if kind == "command":
            return {"kind": kind, "text": text[:80] + ("…" if len(text) > 80 else "")}
        if kind == "url":
            return {"kind": kind, "text": text[:200] + ("…" if len(text) > 200 else "")}
        # 默认: 截断到 200 字
        return {"kind": kind, "text": text[:200] + ("…" if len(text) > 200 else "")}

    if CLARIFICATION_SERVICE is not None:
        try:

            async def _permission_ask_cb(question: dict) -> Optional[str]:
                import sys

                from cli import confirm_tier

                qtext = (question or {}).get("question") or "需要授权"
                pv = _collapse_preview((question or {}).get("preview"))
                # 提权降问 (2026-11-09): question 带 _priv=True (gate 的 priv 分支
                # 注入) → 弹窗多一路「授权 + 输入密码」
                _priv = bool((question or {}).get("_priv"))
                # 确认档位 (2026-11-10): 危险地板 (_priv 或 gate 打的 _dangerous)
                # 任何档位都不免; 非危险时按当前档位 auto-approve。
                # 放行只回 "allow" (单此一次), 不是 "allow_session" (不写会话记忆)。
                _dangerous = _priv or bool((question or {}).get("_dangerous"))

                # 档位自动放行必须排在"有没有 TTY"之前 (2026-11-12 实测根因):
                # 旧代码先判 TTY, 非 TTY 直接 return None, 导致 T1/T2 在
                # 单命令模式 (cli.py "<任务>") 下永远走不到 auto_approve。
                if confirm_tier.decide_before_pty_check(_dangerous):
                    logging.getLogger(__name__).info(
                        "确认档位自动放行 (T%d): %s",
                        confirm_tier.get_tier(),
                        qtext[:120],
                    )
                    return "allow"

                if not (sys.stdin.isatty() and sys.stdout.isatty()):
                    return None

                try:
                    from cli.popups import confirm_permission
                except Exception:
                    from cli.pt_app import pt_confirm

                    ok = await pt_confirm(qtext, default=False)
                    return None if ok is None else ("allow" if ok else "deny")
                # 取消/EOF → None (无法询问), 交给 unaskable_policy 决定, 不二次弹窗
                # T1 (2026-11-06): 不显式传 header → 走 confirm_permission 的
                # 默认值 (含「选『本次会话允许』后同类操作本会话不再问」差异说明)
                answer = await confirm_permission(
                    qtext, preview=pv, password_required=_priv
                )
                # 提权降问: (token, password) 元组 → 取密码, 注册瞬存 key,
                # 调 mark_priv_token; 密码不进 LLM context / 账本 (瞬存一次性)。
                if isinstance(answer, tuple):
                    token, password = answer
                    if token != "allow_with_password":
                        return token
                    try:
                        from core.multi_agent_v2.tools.permission_gate import (
                            mark_priv_token,
                            priv_call_key,
                        )

                        _args = (question or {}).get("_tool_args") or {}
                        _tool = str(
                            (question or {}).get("_tool_name") or "execute_shell"
                        )
                        mark_priv_token(priv_call_key(_tool, _args), password)
                    except Exception:
                        return None
                    return token
                return answer

            CLARIFICATION_SERVICE.set_permission_ask_callback(_permission_ask_cb)
        except Exception as e:
            log_error(f"权限询问回调注册失败: {e}")

    try:
        from cli.permission_service import get_permission_service

        PERMISSION_SERVICE = get_permission_service()
    except Exception as e:
        log_error(f"权限服务导入失败: {e}")

    try:
        from cli.forked_agent_service import get_forked_agent_service

        FORKED_AGENT_SERVICE = get_forked_agent_service()
    except Exception as e:
        log_error(f"Forked Agent服务导入失败: {e}")

    # 2026-10-07 P0: fallback 询问回调注入 (同一并发契约: 函数体内惰性 import;
    # cli/popups 由并行任务提供, 不存在时静默降级为"无法询问")
    try:
        from core.services.fallback_handler import get_fallback_handler

        async def _fallback_ask_cb(prompt: str, options):
            import sys

            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                return None
            try:
                from cli.popups import select_option
            except Exception:
                return None
            # agent 反问 (2026-11-15): 走「其他」默认 + 多选 — 用户可以勾多个
            # 选项或打自定义文本; 系统固定弹窗 (权限三态) 不走这条
            return await select_option(prompt, list(options or []), multi=True)

        get_fallback_handler().ask_user_callback = _fallback_ask_cb
    except Exception as e:
        log_error(f"Fallback询问回调注册失败: {e}")


class EnhancedCLI:
    """增强版CLI — 命令路由主干，实现委托给 handler 模块"""

    def __init__(self):
        self.command_parser = get_command_parser()
        self.thinking_engine = get_thinking_engine()
        self.running = True
        self.debug_mode = False
        self._show_splash = os.environ.get("XIAOLEI_SHOW_SPLASH", "1").lower() not in (
            "0",
            "false",
            "no",
            "off",
        )

        # 会话状态管理
        self.chat_mode = False
        self.chat_history = []
        self.session_id = None
        self.current_mcp_server = None
        self.mcp_session = None

        # 状态栏（延迟到 run() 中初始化）
        self._status_bar = None

        # 折叠输出缓存（用于 /show 命令）
        self._collapsed_outputs = {}

        # MCP 调用历史
        self.mcp_history = []

        # 导入核心服务
        _import_core_services()

        # ── 初始化 Handler 委托 ──
        self.chat_handler = ChatHandler(self)
        self.mcp_handler = McpHandler(self)
        self.task_handler = TaskHandler(self)
        self.utility_handler = UtilityHandler(self)
        self.session_handler = SessionHandler(self)

    def _init_session(self):
        """初始化会话状态"""
        import uuid

        self.session_id = str(uuid.uuid4())[:8]
        self.user_id = os.environ.get("AGENT_USER_ID", "default_user")
        self.chat_history = []
        log_info(f"会话已初始化: {self.session_id}, user_id={self.user_id}")

    # ──────────────────────────────────────────────
    # 命令路由
    # ──────────────────────────────────────────────

    async def handle_command(self, parsed_cmd: ParsedCommand):
        """处理解析后的命令 — 委托给各 handler"""
        cmd_type = parsed_cmd.command_type

        # ── 本地处理的命令 ──
        ## smart_request（fallback）
        if cmd_type not in (
            CommandType.HELP,
            CommandType.QUIT,
            CommandType.EXIT,
            CommandType.CLEAR,
            CommandType.STATUS,
            CommandType.RUN,
            CommandType.ANALYZE,
            CommandType.SCRAPE,
            CommandType.AUTOMATE,
            CommandType.CHAT,
            CommandType.HISTORY,
            CommandType.DEBUG,
            CommandType.THINK,
            CommandType.PLAN,
            CommandType.MCP,
            CommandType.GAME,
            CommandType.FUN,
            CommandType.ART,
            CommandType.AGENT,
            CommandType.REVIEW,
            CommandType.CONFIG,
            CommandType.PLUGIN,
            CommandType.SMART,
            CommandType.RESET,
            CommandType.TEST,
            CommandType.TOOLS,
            CommandType.SHOW,
            CommandType.ORCHESTRATE,
            CommandType.WORKFLOWS,
            CommandType.MODEL,
            CommandType.SAVE,
            CommandType.COMPRESS,
            CommandType.UNDO,
            CommandType.TITLE,
            # ponytail P2: BRANCH/FORK 已删除 (生成分支快照无下游消费方, 死功能)
            CommandType.CMDS,
            CommandType.MEMORY,
            CommandType.LEDGER,
            CommandType.CONTINUE,
            CommandType.SESSIONS,
            CommandType.RECALL,
            CommandType.PROFILE,
            CommandType.LIMITS,
            CommandType.SKILL,
            CommandType.MODE,
            CommandType.SWITCH,
            CommandType.CONFIRM,
            # 会话中插话侧栏 (对标 Claude Code/OpenCode /btw)
            CommandType.BTW,
            # 外层循环 (Outer Loop): /goal 启动/查看/停止, /goal add 追加任务或条件 (顶层 /add 已退役;
            # ADD 枚举留作内部分派, 追加由 handle_loop 路由进 handle_add)
            CommandType.LOOP,
            CommandType.ADD,
            # 2026-10-28: 子代理快捷命令必须在这里 —— 漏了会掉进下面
            # smart_request 兜底, 而兜底传的是 `remaining` (对 `/task 查一下`
            # 是空串) → handle_smart_request("") 立刻 return → 命令纯静默,
            # 用户看到"执行完没有任何回复"。
            CommandType.TASK_AGENT,
            CommandType.EXPLORE_AGENT,
            CommandType.ANALYZE_AGENT,
            CommandType.BUILD_AGENT,
            CommandType.SCHEDULE,
            CommandType.WEBHOOK,
            CommandType.CHECKPOINT,
        ):
            await self.chat_handler.handle_smart_request(parsed_cmd.remaining)
            return

        # ── 委托到 handler ──
        handler_map = {
            CommandType.HELP: lambda: self.utility_handler.handle_help(
                parsed_cmd.remaining[6:].strip()
                if (parsed_cmd.remaining or "").startswith("search")
                else ""
            ),
            CommandType.QUIT: lambda: self.utility_handler.handle_quit(),
            CommandType.EXIT: lambda: self.utility_handler.handle_quit(),
            CommandType.CLEAR: lambda: self.utility_handler.handle_clear(),
            CommandType.STATUS: lambda: self.utility_handler.handle_status(),
            CommandType.DEBUG: lambda: self.utility_handler.handle_debug(),
            CommandType.THINK: lambda: self.utility_handler.handle_think(),
            CommandType.PLAN: lambda: self.utility_handler.handle_plan(),
            CommandType.RESET: lambda: self.utility_handler.handle_reset(parsed_cmd),
            CommandType.HISTORY: lambda: self.utility_handler.handle_history(),
            CommandType.TOOLS: lambda: self.utility_handler.handle_tools(),
            CommandType.SHOW: lambda: self.utility_handler.handle_show(parsed_cmd),
            CommandType.TEST: lambda: self.utility_handler.handle_test(parsed_cmd),
            CommandType.RUN: lambda: self.chat_handler.handle_run(parsed_cmd),
            CommandType.ANALYZE: lambda: self.chat_handler.handle_analyze(parsed_cmd),
            CommandType.SCRAPE: lambda: self.chat_handler.handle_scrape(parsed_cmd),
            CommandType.AUTOMATE: lambda: self.chat_handler.handle_automate(parsed_cmd),
            CommandType.CHAT: lambda: self.chat_handler.handle_chat(parsed_cmd),
            CommandType.SMART: lambda: self.chat_handler.handle_smart(parsed_cmd),
            CommandType.ORCHESTRATE: lambda: self.chat_handler.handle_orchestrate(
                parsed_cmd
            ),
            CommandType.TASK_AGENT: lambda: self.chat_handler.handle_task_subagent(
                parsed_cmd
            ),
            CommandType.EXPLORE_AGENT: lambda: self.chat_handler.handle_explore_subagent(
                parsed_cmd
            ),
            CommandType.ANALYZE_AGENT: lambda: self.chat_handler.handle_analyze_subagent(
                parsed_cmd
            ),
            CommandType.BUILD_AGENT: lambda: self.chat_handler.handle_build_subagent(
                parsed_cmd
            ),
            CommandType.WORKFLOWS: lambda: self.chat_handler.handle_workflows(
                parsed_cmd
            ),
            CommandType.MCP: lambda: self.mcp_handler.handle_mcp(parsed_cmd),
            CommandType.GAME: lambda: self.task_handler.handle_game(parsed_cmd),
            CommandType.FUN: lambda: self.task_handler.handle_fun(parsed_cmd),
            CommandType.ART: lambda: self.task_handler.handle_art(parsed_cmd),
            CommandType.AGENT: lambda: self.task_handler.handle_agent(parsed_cmd),
            CommandType.REVIEW: lambda: self.task_handler.handle_review(parsed_cmd),
            CommandType.CONFIG: lambda: self.task_handler.handle_config(parsed_cmd),
            CommandType.PLUGIN: lambda: self.task_handler.handle_plugin(parsed_cmd),
            CommandType.MODEL: lambda: self.task_handler.handle_model(parsed_cmd),
            # 会话/上下文管理（对标 hermes CLI）
            CommandType.SAVE: lambda: self.session_handler.handle_save(parsed_cmd),
            CommandType.COMPRESS: lambda: self.session_handler.handle_compress(
                parsed_cmd
            ),
            CommandType.UNDO: lambda: self.session_handler.handle_undo(parsed_cmd),
            CommandType.TITLE: lambda: self.session_handler.handle_title(parsed_cmd),
            # ponytail P2: BRANCH/FORK 已删除
            CommandType.CMDS: lambda: self.session_handler.handle_cmds(parsed_cmd),
            # 记忆/系统机制命令
            CommandType.MEMORY: lambda: self.session_handler.handle_memory(parsed_cmd),
            CommandType.LEDGER: lambda: self.session_handler.handle_ledger(parsed_cmd),
            CommandType.CONTINUE: lambda: self.session_handler.handle_continue(
                parsed_cmd
            ),
            # 机制命令 (系统已有机制的 CLI 暴露)
            CommandType.SESSIONS: lambda: self.session_handler.handle_sessions(
                parsed_cmd
            ),
            CommandType.RECALL: lambda: self.session_handler.handle_recall(parsed_cmd),
            CommandType.PROFILE: lambda: self.session_handler.handle_profile(
                parsed_cmd
            ),
            CommandType.LIMITS: lambda: self.session_handler.handle_limits(parsed_cmd),
            # Skill 机制 + 模式切换 (可插拔热加载面)
            CommandType.SKILL: lambda: self.session_handler.handle_skill(parsed_cmd),
            CommandType.MODE: lambda: self.session_handler.handle_mode(parsed_cmd),
            # 对话线切换 (跨 C 线对话, 对齐 OpenCode/Claude Code)
            CommandType.SWITCH: lambda: self.session_handler.handle_switch(parsed_cmd),
            # 确认档位 (2026-11-10: T0/T1/T2, 查看/手切)
            CommandType.CONFIRM: lambda: self.session_handler.handle_confirm(
                parsed_cmd
            ),
            # 会话中插话侧栏 (对标 Claude Code/OpenCode /btw) — 无状态模块函数
            CommandType.BTW: lambda: _btw_handle_btw(self, parsed_cmd),
            # 全屏 TUI: 复制全部日志到剪贴板
            CommandType.COPY_ALL: lambda: self._copy_all_log(),
            # 外层循环：/goal 启动/查看/停止，/goal add 追加任务或条件（顶层 /add 已退役）
            CommandType.LOOP: lambda: handle_loop(parsed_cmd, self),
            CommandType.ADD: lambda: handle_add(parsed_cmd, self),
            CommandType.SCHEDULE: lambda: handle_schedule(parsed_cmd, self),
            CommandType.WEBHOOK: lambda: handle_webhook(parsed_cmd, self),
            CommandType.CHECKPOINT: lambda: handle_checkpoint(parsed_cmd, self),
        }

        handler = handler_map.get(cmd_type)
        if handler:
            # 全屏 TUI: 同步 handler 丢 worker 线程 (里面的 curses 选择器 / input()
            # 才能在事件循环线程之外阻塞等结果, 否则只能降级成"交互弹窗不受支持")
            # async handler 直接在事件循环线程 await (maybe_offload 内部已判断)
            from cli.tui_bridge import maybe_offload

            await maybe_offload(handler)
        else:
            # P0-1: 先查插件注册的 CLI 子命令 (boot_plugin_layer 暂存), 再走 smart_request 兜底
            try:
                from core.plugin_registry import get_cli_plugin_commands

                _plugin_cmd = get_cli_plugin_commands().get(parsed_cmd.action)
                if _plugin_cmd is not None:
                    from cli.tui_bridge import maybe_offload

                    await maybe_offload(lambda: _plugin_cmd(parsed_cmd.remaining))
                    return
            except Exception:
                pass
            # 兜底: 用 `remaining` 再退到 `action`。命令型输入 (`/xxx 内容`) 把内容
            # 放在 action 里, remaining 是空串 —— 只传 remaining 会让
            # `handle_smart_request("")` 立刻 return, 命令纯静默 (2026-10-28)。
            _fallback_text = (parsed_cmd.remaining or "").strip() or (
                parsed_cmd.action or ""
            ).strip()
            await self.chat_handler.handle_smart_request(_fallback_text)

    # ──────────────────────────────────────────────
    # 全屏 TUI: "全部复制"日志
    # ──────────────────────────────────────────────

    def _copy_all_log(self) -> None:
        """把全屏 TUI 日志区全部内容复制到系统剪贴板。

        只在 TUI 激活时有效 (pt_app.install_output_bridge 登记了 PTInputSession);
        非 TUI 会话静默不做。由 /copy-all 命令触发。
        """
        from cli import tui_bridge

        sess = tui_bridge.active_session()
        if sess is not None:
            sess.copy_all_log()

    # ──────────────────────────────────────────────
    # 欢迎界面
    # ──────────────────────────────────────────────

    def print_welcome(self):
        if not getattr(self, "_show_splash", False):
            return
        print("\033c", end="")
        brand = "rgb(245,140,100)"  # 亮橙 (更亮)
        accent = "rgb(210,180,140)"  # 浅金
        dim = "rgb(130,130,130)"  # 更浅灰
        gold = "rgb(230,190,100)"  # 亮金

        from rich.align import Align
        from rich.console import Console as RC
        from rich.panel import Panel
        from rich.table import Table
        from rich.text import Text

        rc = RC()

        # ═══════ Card ═══════
        logo = Text()
        logo.append("__  _____   _   ___  _    ___ ___ \n", style=f"bold {brand}")
        logo.append("\\ \\/ /_ _| /_\\ / _ \\| |  | __|_ _|\n", style=f"bold {brand}")
        logo.append(" >  < | | / _ \\ (_) | |__| _| | | \n", style=f"bold {brand}")
        logo.append("/_/\\_\\___/_/ \\_\\___/|____|___|___|\n", style=f"bold {brand}")
        logo.append("━" * 36 + "\n\n", style=f"rgb(80,80,80)")
        logo.append("Multi-Agent CLI\n", style=f"italic {accent}")
        logo.append("\n")
        logo.append("session ", style=dim)
        logo.append(self.session_id or "...", style="white")

        # Stats row
        agent_count = tool_total = mcp_count = 0
        try:
            from core.multi_agent_v2.tools.tool_registry import get_tool_registry

            s = get_tool_registry().get_available_tools_summary()
            tool_total = s.get("total", 0)
            mcp_count = s.get("mcp_connected", 0)
        except Exception:
            pass
        try:
            import yaml

            cfg = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "config",
                "agents.yml",
            )
            with open(cfg) as f:
                agent_count = len(yaml.safe_load(f).get("agents", {}))
        except Exception:
            pass

        stats = Text("\n")
        if agent_count:
            stats.append("⬤ ", style=gold)
            stats.append(f"{agent_count} agents", style="white")
        if tool_total:
            stats.append("  ⬤ ", style=dim)
            stats.append(f"{tool_total} tools", style="white")
        elif not tool_total:
            stats.append("  ◌ ", style=dim)
            stats.append("tools...", style=dim)
        if mcp_count:
            stats.append("  ⬤ ", style=dim)
            stats.append(f"{mcp_count} mcp", style="white")
        elif not mcp_count:
            stats.append("  ◌ ", style=dim)
            stats.append("mcp...", style=dim)
        logo.append(stats)

        rc.print(
            Align.center(
                Panel(logo, border_style=brand, padding=(0, 4, 0, 4), _allow_box=True),
                vertical="middle",
            )
        )
        rc.print()

        # ═══════ Commands ═══════
        rc.print(Align.center(Text("─  Commands  ─", style=f"bold {accent}")))
        rc.print()

        cmd_table = Table(show_header=False, box=None, padding=(0, 4, 0, 0))
        cmd_table.add_column("cmd", style=f"bold {brand}", no_wrap=True, width=15)
        cmd_table.add_column("desc", style="white")
        cmd_table.add_row('/run "task"', "Execute a workflow")
        cmd_table.add_row("/chat", "Start conversation mode")
        cmd_table.add_row('/smart "task"', "Multi-agent collaboration")
        cmd_table.add_row("/help", "Show all commands")
        rc.print(Align.center(cmd_table))

        import random

        tips = [
            "Try /mcp agency to connect MCP servers",
            "Natural language works without any / prefix",
            "Use /orchestrate for multi-agent workflows",
            "/clear to clean up, /tools to browse tools",
            "日志区可拖选复制 · Option+拖选 用终端原生选区",
            "拖选停在窗口上/下边缘会自动继续滚动, 可整段选出屏外日志",
        ]
        rc.print()
        rc.print(Align.center(Text(random.choice(tips), style=dim)))
        rc.print()

        # 复制方式固定说明 (2026-11-08 用户要求"在欢迎屏说清楚") —— 不进 random 池,
        # 每次启动都看得见: 应用内选区是默认通道, Option 是终端原生选区兜底。
        rc.print(
            Align.center(
                Text("复制: 日志区左键拖选 = 选中复制 · 单击某行 = 复制整行", style=dim)
            )
        )
        rc.print(
            Align.center(
                Text("想要终端原生选区: 按住 Option 再拖 (终端自己的高亮)", style=dim)
            )
        )
        rc.print(
            Align.center(
                Text(
                    "│ Ctrl+A（空输入时）              │ 日志区全部内容，不限可见窗口",
                    style=dim,
                )
            )
        )
        rc.print()

    # ──────────────────────────────────────────────
    # 共享辅助方法
    # ──────────────────────────────────────────────

    def _display_collapsible_result(
        self, title: str, content: str, collapsed: bool = True, max_chars: int = 500
    ) -> str:
        """显示可折叠的结果"""
        from rich.panel import Panel

        from cli.colors import INACTIVE, SUBTLE, _console

        result_id = hashlib.md5(title.encode()).hexdigest()[:8]

        if len(content) <= max_chars:
            _console.print(
                Panel(content, title=title, border_style=SUBTLE, padding=(0, 2))
            )
        else:
            preview = content[:max_chars]
            remaining_count = len(content) - max_chars
            _console.print(
                Panel(
                    f"{preview}\n\n[{INACTIVE}]...（剩余 {remaining_count} 字符，/show {result_id} 展开全文）[/{INACTIVE}]",
                    title=f"[+] {title}",
                    border_style=SUBTLE,
                    padding=(0, 2),
                )
            )
            if not hasattr(self, "_collapsed_outputs"):
                self._collapsed_outputs = {}
            self._collapsed_outputs[result_id] = content

        return result_id

    def _categorize_error(self, error_class: str, error_msg: str) -> list:
        """根据错误类型自动生成恢复建议"""
        suggestions = []
        msg_lower = error_msg.lower()

        network_kw = [
            "connection",
            "timeout",
            "network",
            "dns",
            "refused",
            "unreachable",
            "socket",
            "reset",
        ]
        if any(kw in msg_lower for kw in network_kw):
            suggestions.append("Check your network connection and try again")
            suggestions.append("Use /mcp status to verify MCP server connectivity")

        if "ModuleNotFoundError" in error_class or "ImportError" in error_class:
            suggestions.append(
                "Run 'pip install -r requirements.txt' to install dependencies"
            )

        if "KeyError" in error_class or "AttributeError" in error_class:
            suggestions.append("This may be a configuration issue. Try /config show")

        json_kw = ["json.decoder.jsondecodeerror", "parse", "unexpected token"]
        if any(kw in msg_lower for kw in json_kw):
            suggestions.append(
                "Check that the input is valid JSON or the expected format"
            )

        if "PermissionError" in error_class:
            suggestions.append(
                "You may need to grant permission via the permission service"
            )

        if "FileNotFoundError" in error_class:
            suggestions.append("Check that the file path exists and is accessible")

        return suggestions

    def _display_error_panel(
        self,
        error: Exception,
        context: str = "",
        suggestions: Optional[List[str]] = None,
    ) -> None:
        """显示带建议操作的错误面板"""
        from rich.panel import Panel
        from rich.syntax import Syntax

        from cli.colors import ERROR, INACTIVE, SUBTLE, WARNING, _console

        tb = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        )
        error_class = type(error).__name__

        auto_suggestions = self._categorize_error(error_class, str(error))
        all_suggestions = (suggestions or []) + auto_suggestions

        _console.print()
        _console.print(
            Panel(
                f"[bold {ERROR}]⚠️  {error_class}[/bold {ERROR}]  {str(error)[:200]}",
                title=f"❌ {context or 'Error'}",
                border_style=ERROR,
                padding=(0, 2),
            )
        )

        if all_suggestions:
            _console.print(f"  [{WARNING}]→ Suggestions:[/{WARNING}]")
            for s in all_suggestions:
                _console.print(f"    [{INACTIVE}]·[/{INACTIVE}] {s}")

        if len(tb) > 200:
            key = hashlib.md5(tb.encode()).hexdigest()[:8]
            _console.print(
                Panel(
                    Syntax(tb, "python", theme="monokai", line_numbers=True),
                    title=f"[+] 堆栈 (/show {key})",
                    border_style=SUBTLE,
                    padding=(0, 1),
                )
            )
            if not hasattr(self, "_collapsed_outputs"):
                self._collapsed_outputs = {}
            self._collapsed_outputs[key] = tb
        else:
            _console.print(
                Panel(
                    Syntax(tb, "python", theme="monokai"),
                    title="堆栈",
                    border_style=SUBTLE,
                    padding=(0, 1),
                )
            )
        _console.print()

    def _display_workflow_result(self, result: Dict[str, Any]):
        """显示工作流结果 — 简洁风格。

        单一裁决（与 `chat_handler._render_agent_result` 同一条规则）:
        **只要有正文就必须显示**。收尾状态不理想（success=False）时加一行说明，
        但绝不把正文丢掉。

        2026-10-28 真机: 旧实现两处静默丢弃 ——
          ① `if not success: print_error(); return` → 答完了却只打"执行失败";
          ② `if final_result and len(str(final_result)) > 10` → 短答案
             （"是，内容一致。" 7 字）连一个字都不打，用户看到的就是
             "执行完什么都没说"。
        """
        from cli.colors import _console  # noqa: F401  (保留: 调用方可能沿用)

        greeting_message = result.get("greeting_message")
        if greeting_message:
            print()
            print_color(greeting_message, CliColors.CYAN)
            print()
            return

        final_result = str(result.get("result", "") or "").strip()
        if _is_mock_text(final_result):
            # `[LLM_MOCK] 系统正在处理您的请求...` 是后端全挂的占位哨兵, 不是正文。
            # 2026-10-28 真机: 上面刚打完"任务未按预期收尾", 下面又把这句假话
            # 当答案打给用户 —— 当空正文, 走报错分支。
            final_result = ""

        if not result.get("success"):
            if not final_result:
                print_error(result.get("error", "执行失败"))
                return
            # 有正文 = 有交付。收尾不理想只加一行说明，不吞正文。
            _why = str(result.get("error") or "").strip()
            print_warning(
                f"⚠️ 任务未按预期收尾{(': ' + _why) if _why else ''}"
                " —— 以下是模型已给出的内容"
            )

        if final_result:
            elapsed = result.get("total_time", 0)
            header = "Result"
            if elapsed:
                header += f"  \033[2m·  {elapsed:.1f}s\033[0m"
            print(f"\n  \033[1;37m◇ \033[0m\033[1m{header}\033[0m")
            print(f"  {final_result}")

    # ──────────────────────────────────────────────
    # 主循环
    # ──────────────────────────────────────────────

    async def run(self):
        """运行CLI主循环 — 委托给 REPL 实现"""
        from cli.repl import REPL

        repl = REPL(self)
        await repl.run()


# ──────────────────────────────────────────────
# 模块级函数
# ──────────────────────────────────────────────


async def main(
    log_file: Optional[str] = None,
    log_to_console: bool = True,
    show_splash: bool = False,
):
    """主入口"""
    from cli.logging_system import init_logger

    init_logger(log_file=log_file or "", log_to_console=log_to_console)

    # 2026-11-18 (10:32 现场): 交互路径 boot 前必须灌凭据 dotenv —— 非交互路径
    # (cli.py::_prepare_runtime) 一直是"先 load_credential_env 再 boot"，交互路径
    # 漏了这一步 → env 门控插件 (github_mcp 读 GITHUB_PERSONAL_ACCESS_TOKEN) 在
    # register() 那一刻判"缺 token 跳过注册"，LLM 工具表里整类工具缺席，agent
    # 只能退化成 web_search/fetch_url/shell。llm_backend import 期的 dotenv 加载
    # 发生在首次 LLM 调用 (延迟 import)，晚于 boot，救不了门控。
    # 与 _prepare_runtime 同一语义：user .env override → .op.env → 项目 .env 补缺。
    try:
        from core.engine.dotenv_loader import load_credential_env

        _loaded_env = load_credential_env(
            project_env=Path(__file__).resolve().parents[1] / ".env"
        )
        if _loaded_env:
            log_info(f"凭据 dotenv 已灌入: {', '.join(p.name for p in _loaded_env)}")
    except Exception as e:
        log_warning(f"凭据 dotenv 加载失败（env 门控插件可能缺席）: {e}")

    # P0-1: 插件系统启动通电 — 新系统 (PluginManager) + 旧系统 (PluginLoader) 自动补载
    try:
        from core.plugin_registry import boot_plugin_layer

        await boot_plugin_layer()
    except Exception as e:
        log_warning(f"插件系统启动通电失败（非致命）: {e}")

    # P1-6: 连接插件声明的 MCP server（对齐 system_init.py 的完整启动序）
    try:
        from core.mcp.plugin_bridge import (
            connect_all_plugin_mcp_servers,
            connect_automation_mcp_servers,
        )

        _connected, _failed = await connect_all_plugin_mcp_servers()
        if _connected:
            log_info(f"插件MCP连接成功: {_connected}")
        if _failed:
            log_warning(f"插件MCP连接失败: {_failed}")
        # 2026-12-02 Phase 1: .mcp.json 的 computer/agent-browser 接入生产客户端
        await connect_automation_mcp_servers()
    except Exception as e:
        log_warning(f"插件MCP桥接失败（非致命）: {e}")

    # 启动重扫后台子代理终态 — 对标 OpenCode kv marker re-admit:
    # 进程重启后, 已落盘 ~/.xiaolei/subagent_sessions 的后台任务终态重新投进
    # mailbox, 让 wait_agent/list_agents 仍能查到。gate: XIAOLEI_RESCAN_SUBAGENT=0 关。
    try:
        from core.multi_agent_v2.agents.subagent.rescan import rescan_terminal_sessions

        _rescanned = rescan_terminal_sessions()
        if _rescanned.get("rescanned"):
            log_info(
                f"子代理启动重扫: re-admit {_rescanned['rescanned']} 个终态后台任务"
            )
    except Exception as e:
        log_warning(f"子代理启动重扫失败（非致命）: {e}")

    cli = EnhancedCLI()
    cli._show_splash = cli._show_splash or show_splash
    cli._init_session()
    # 2026-11-22 事件/触发式外循环（B）：启动自动续接一轮 pending /loop 循环。
    # env 门控默认关；异常静默，绝不阻断启动。C（触发目录）在 repl 建 session 后挂。
    try:
        from cli.loop_trigger import maybe_autoresume_once

        await maybe_autoresume_once(cli)
    except Exception as e:
        log_warning(f"loop 启动续接失败（非致命）: {e}")
    await cli.run()


def parse_args():
    """解析命令行参数"""
    import sys

    my_args = [
        "--log-file",
        "-l",
        "--no-console-log",
        "--dual-terminal",
        "-d",
        "--single-terminal",
        "-s",
        "--splash",
    ]
    has_my_args = any(arg in sys.argv for arg in my_args)

    if not has_my_args:
        return argparse.Namespace(
            log_file=None,
            no_console_log=False,
            dual_terminal=False,
            single_terminal=False,
            show_splash=False,
        )

    parser = argparse.ArgumentParser(description="小雷版小龙虾 AI Agent CLI")
    parser.add_argument(
        "--log-file",
        "-l",
        type=str,
        default=None,
        help="日志文件路径（用于双终端模式）",
    )
    parser.add_argument(
        "--no-console-log", action="store_true", help="不在终端输出日志（用于日志面板）"
    )
    parser.add_argument(
        "--dual-terminal",
        "-d",
        action="store_true",
        default=False,
        help="启用双终端模式",
    )
    parser.add_argument(
        "--single-terminal",
        "-s",
        action="store_true",
        default=False,
        help="禁用双终端模式",
    )
    parser.add_argument(
        "--splash",
        action="store_true",
        default=False,
        dest="show_splash",
        help="显示启动欢迎画面 (默认不显示; 也可用环境变量 XIAOLEI_SHOW_SPLASH=1)",
    )
    return parser.parse_args()


def is_in_tmux():
    """检查是否在 tmux 环境中"""
    return os.environ.get("TMUX") is not None


def setup_dual_terminal():
    """设置双终端模式"""
    if not shutil.which("tmux"):
        print("⚠️  tmux 未安装，无法启用双终端模式")
        print("   安装方式: macOS: brew install tmux, Ubuntu: sudo apt install tmux")
        return False

    script_dir = Path(__file__).parent
    log_file = str(script_dir / "logs" / "agent.log")
    (script_dir / "logs").mkdir(exist_ok=True)
    Path(log_file).write_text("", encoding="utf-8")

    session_name = "xiaolei_agent"
    result = subprocess.run(
        ["tmux", "has-session", "-t", session_name], capture_output=True
    )

    if result.returncode == 0:
        subprocess.run(["tmux", "attach-session", "-t", session_name])
        return True

    try:
        subprocess.run(["tmux", "new-session", "-d", "-s", session_name, "-n", "Agent"])
        subprocess.run(
            ["tmux", "set-option", "-t", session_name, "history-limit", "10000"]
        )
        subprocess.run(["tmux", "set-option", "-t", session_name, "mouse", "on"])
        subprocess.run(["tmux", "split-window", "-h"])
        subprocess.run(["tmux", "resize-pane", "-L", "70"])
        subprocess.run(
            [
                "tmux",
                "send-keys",
                "-t",
                f"{session_name}:Agent.0",
                f"cd '{script_dir}' && python cli.py --dual-terminal",
                "C-m",
            ]
        )
        subprocess.run(
            [
                "tmux",
                "send-keys",
                "-t",
                f"{session_name}:Agent.1",
                f"cd '{script_dir}' && tail -f '{log_file}'",
                "C-m",
            ]
        )
        subprocess.run(["tmux", "select-pane", "-t", "0"])
        subprocess.run(["tmux", "attach-session", "-t", session_name])
        return True
    except Exception as e:
        print(f"❌ 启动双终端模式失败: {e}")
        return False


if __name__ == "__main__":
    args = parse_args()

    enable_dual = args.dual_terminal or (
        not args.single_terminal and os.environ.get("TMUX") is None
    )

    if enable_dual and shutil.which("tmux"):
        if setup_dual_terminal():
            sys.exit(0)

    asyncio.run(
        main(
            log_file=args.log_file,
            log_to_console=not args.no_console_log,
            show_splash=args.show_splash,
        )
    )
