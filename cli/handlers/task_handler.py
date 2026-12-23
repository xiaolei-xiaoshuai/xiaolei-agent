"""Task-related handlers — game, fun, art, agent, review, config, plugin commands."""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from cli.colors import CliColors, print_color, print_error, print_success, print_warning, print_info
from cli.command_parser import ParsedCommand
from cli.logging_system import log_error


def _split_agent_action(action_text: str, remaining: str = "") -> Tuple[str, str]:
    """/agent 的动作拆分 — 返回 (首词小写, 其余文本)。

    `/agent` 在 command_parser 的 `_nl_commands` 里（参数可能含空格），action 是
    **整句**：`/agent analyze 审查代码` → action="analyze 审查代码"。
    旧实现直接 `action.lower() in ("list", "call", "analyze", ...)` 整句比对，
    导致 `/agent call`、`/agent analyze <任务>` 全部落到帮助分支（2026-10-28 实锤）。
    这里拆回首词，把其余文本（含解析器留下的 remaining）拼接给具体分支。
    """
    import re as _re
    # 兜底剥 C0 + 其后 ASCII 字母/括号 (与 command_parser.parse 入口同规则)。
    # 输入层漏进来的 ESC 字节若绕过入口 (例如面板回填/历史补全), 仍会在 action
    # 尾部污染 "list\x1b", 让所有子命令落到 else 分支甩整页帮助 (2026-10-28 真机踩坑)。
    _ctrl_re = _re.compile(
        r"[\x00-\x1f][A-Za-z();,\[\]0-9#]*"
        r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]"
    )
    cleaned = str(action_text or "")
    for _ in range(4):
        cleaned = _ctrl_re.sub("", cleaned)
    raw = " ".join(cleaned.split())
    head, _, tail = raw.partition(" ")
    extra = str(remaining or "").strip()
    return head.lower(), " ".join((tail + " " + extra).split())


def _is_interactive_agent_picker() -> bool:
    """/agent list 挑选器门控: 双 TTY 才开交互选择器 (与 session_handler._is_interactive 同口径)。

    非双 TTY (管道/CI/重定向) → False, 调用方回落文本列表。
    """
    import sys
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


class TaskHandler:
    """Handles game, fun, art, agent, review, config, plugin, smart commands."""

    def __init__(self, cli):
        self.cli = cli


    def _pick_recent_agent(self) -> int:
        """/agent list 挑选器: ↑↓ 选, 回车看该 agent 执行流水. 返回选中 index.

        非交互终端 / 无 curses / 无子代理记录 → 返回 -1 (调用方回落文本列表)。
        ESC 取消也返回 -1 (别甩一屏列表)。

        注意: 本方法只做数据面 (取最近列表 + 标签) 与返回 index, **不**在这里
        调 curses_radiolist —— 同步阻塞弹窗必须丢 worker 线程, 由调用方
        `await maybe_offload(...)` 执行, 否则全屏 TUI 会报"交互弹窗不受支持"。
        """
        try:
            from cli.agent_peek import recent_agents
            rows = recent_agents(limit=20)
            if not rows:
                return -1
            if not _is_interactive_agent_picker():
                return -1
            self._agent_picker_rows = rows
            self._agent_picker_labels = [
                f"{i}) {r['session_id'][:8]}  "
                f"{r['status'] + ('/' + r['phase'] if r['phase'] else '')}  "
                f"{r['age']}  {r['messages']} 条  {r['task']}"
                for i, r in enumerate(rows, 1)
            ]
            return 0
        except Exception:
            return -1

    def _agent_picker_pick(self) -> int:
        """全屏 TUI 下由 `maybe_offload` 在 worker 线程调用的同步挑选器. 返回 index."""
        from cli.curses_ui import curses_radiolist
        labels = getattr(self, "_agent_picker_labels", [])
        idx = curses_radiolist(
            "挑个子代理看执行流水？", labels, selected=0,
            cancel_returns=-1, searchable=True,
            description="↑↓ 选 · 回车看流水 · ESC 取消",
        )
        if idx is None or idx < 0:
            return -1
        rows = getattr(self, "_agent_picker_rows", [])
        if idx >= len(rows):
            return -1
        return int(idx)

    # ──────────────────────────────────────────────
    # /game
    # ──────────────────────────────────────────────

    async def handle_game(self, parsed_cmd: ParsedCommand):
        """处理游戏命令"""
        game_type = parsed_cmd.action.lower() if parsed_cmd.action else ""

        from cli.games import GameModule

        if game_type == "guess":
            await GameModule.play_guess_number()
        elif game_type == "rps":
            await GameModule.play_rock_paper_scissors()
        elif game_type == "dice":
            await GameModule.dice_roll()
        else:
            print_color("\n🎮 小游戏菜单", CliColors.CYAN)
            print_color("────────────────", CliColors.GRAY)
            print_color("/game guess - 猜数字游戏", CliColors.WHITE)
            print_color("/game rps - 石头剪刀布", CliColors.WHITE)
            print_color("/game dice - 掷骰子", CliColors.WHITE)

    # ──────────────────────────────────────────────
    # /fun
    # ──────────────────────────────────────────────

    async def handle_fun(self, parsed_cmd: ParsedCommand):
        """处理趣味命令"""
        fun_type = parsed_cmd.action.lower() if parsed_cmd.action else ""

        from cli.fun_tools import FunTools

        if fun_type == "joke":
            await FunTools.random_joke()
        elif fun_type == "fact":
            await FunTools.random_fact()
        elif fun_type == "fortune":
            await FunTools.fortune()
        else:
            print_color("\n😄 趣味工具", CliColors.CYAN)
            print_color("────────────────", CliColors.GRAY)
            print_color("/fun joke - 随机笑话", CliColors.WHITE)
            print_color("/fun fact - 冷知识", CliColors.WHITE)
            print_color("/fun fortune - 今日运势", CliColors.WHITE)

    # ──────────────────────────────────────────────
    # /art
    # ──────────────────────────────────────────────

    async def handle_art(self, parsed_cmd: ParsedCommand):
        """处理ASCII艺术命令"""
        art_type = parsed_cmd.action.lower() if parsed_cmd.action else ""

        from cli.ascii_art import ASCIIArt

        if art_type == "cat":
            await ASCIIArt.show_cat()
        elif art_type == "dog":
            await ASCIIArt.show_dog()
        elif art_type == "rocket":
            await ASCIIArt.show_rocket()
        else:
            print_color("\n🎨 ASCII艺术", CliColors.CYAN)
            print_color("────────────────", CliColors.GRAY)
            print_color("/art cat - 猫咪", CliColors.WHITE)
            print_color("/art dog - 狗狗", CliColors.WHITE)
            print_color("/art rocket - 火箭", CliColors.WHITE)

    # ──────────────────────────────────────────────
    # /agent
    # ──────────────────────────────────────────────

    async def _peek_or_focus(self, sid: str, detail: str = "flow", limit: int = 40) -> None:
        """在全屏 TUI 模式下进入子代理聚焦窗口（只看，不排队）；否则打印静态快照。"""
        from cli import tui_bridge
        if tui_bridge.is_active():
            pt_app = tui_bridge.active_session()
            if pt_app is not None and pt_app._enter_view_focus(sid):
                return
        from cli.agent_peek import show_agent
        await show_agent(sid, detail=detail, limit=limit)

    async def handle_agent(self, parsed_cmd: ParsedCommand):
        """处理Agent命令 — 统一 /agent 命令面（两条线合并收口，2026-10-28）。

        动态（跑的时候）与 事后（跑完了）两套能力并存，但入口收口到一个：
          最省事 / 翻查（我这条线 agent_peek，静态快照）：
            /agent              最近一个子代理
            /agent list         列表（带序号）
            /agent 1           第 1 个（序号）
            /agent <id>        静态快照（--full 原文 / --limit N）
          跟随 / 全文（另一条线 subagent_view，动态）：
            /agent watch <id>  切进子代理视角实时跟随，Ctrl-C 退视角不关 CLI
            /agent log <id> [N] 一次性看最近 N 条完整流水（不截断）
        调用旧 Agent（原有语义）：
            /agent call <Agent> <任务> / /agent analyze <任务> …
        """
        action, rest = _split_agent_action(parsed_cmd.action, parsed_cmd.remaining)

        from cli.agent_tools import AgentTools
        from cli.agent_peek import (
            looks_like_index, looks_like_session_id,
            resolve_recent, show_agent, show_latest, show_recent,
        )

        def _flags(text: str) -> tuple:
            # --limit N 被 parser 当参数收走（params），--full 留在文本里
            raw = (getattr(parsed_cmd, "params", None) or {}).get("limit")
            try:
                limit = max(1, min(int(raw), 500)) if raw is not None else 40
            except (TypeError, ValueError):
                limit = 40
            return ("full" if "--full" in text else "flow"), limit

        # ── 切入子代理会话（2026-10-29 用户拍板: 跟 OpenCode 同款「点进去继续」）──
        # 与 /agent watch（只读跟随）区别: enter = 接管输入框, 敲字直接进它的上下文。
        if action in ("enter", "switch", "go", "in"):
            await self._enter_subagent(rest)
            return
        if action in ("exit", "leave", "back", "out"):
            await self._exit_subagent()
            return

        # ── 动态 / 全文（另一条线 subagent_view）──────────────────
        # 必须先于"裸 /agent = 最近快照"判定：/agent watch 与 /agent log 走这条。
        if action in ("watch", "log"):
            if action == "watch":
                if rest:
                    await self._watch_subagent(rest)
                else:
                    print_error("用法: /agent watch <id>（先 /agent list 看 id/序号）")
            else:  # log
                self._log_subagent(rest)
            return

        # ── 最省事的三种用法（静态快照）────────────────────────
        if not action or action.startswith("--"):
            detail, limit = _flags(action + " " + rest)
            await show_latest(detail=detail, limit=limit)
            return
        if action == "list":
            # 翻查型最近列表（省事、带序号）—— 我这条线 agent_peek。
            # 2026-11-06: 交互终端下改走 ↑↓ 挑选器, 选中直接看该 agent 执行流水;
            # 非交互/选择器不可用时回落文本列表 (脚本与测试口径不变)。
            idx = self._pick_recent_agent()
            if idx < 0:
                await show_recent()      # 非交互 / ESC 取消 / 无记录 → 打印文本列表
                return
            # 全屏 TUI: 同步 curses 弹窗必须丢 worker 线程 (可能阻塞等用户按键)。
            from cli.tui_bridge import maybe_offload
            picked_idx = await maybe_offload(self._agent_picker_pick)
            rows = getattr(self, "_agent_picker_rows", [])
            if picked_idx is None or picked_idx < 0 or picked_idx >= len(rows):
                await show_recent()
                return
            sid = str(rows[picked_idx]["session_id"])
            detail, limit = _flags(rest)
            await show_agent(sid, detail=detail, limit=limit)
            return
        if action == "ls":
            # "在跑/最近"列表（带 live ★标记、profile、state）—— 它那条线 subagent_view
            from cli.subagent_view import render_subagent_list
            print(render_subagent_list())
            return
        if looks_like_index(action):
            sid = resolve_recent(action)
            if sid:
                detail, limit = _flags(rest)
                await self._peek_or_focus(sid, detail=detail, limit=limit)
            else:
                await show_recent()   # 越界 → 退回列表，别报错骂人
            return

        # ── 完整 id / 旧语义 ──────────────────────────────
        # 用户拍板 (2026-10-28 晚, 修订): 裸 `/agent <id>` = **静态快照**，与
        # `/agent`（最近一个）、`/agent 1`（序号）同一渲染器（头/行一致）。
        # 实时跟随必须显式 `/agent watch <id>` —— 已结束的会话直接给结果更省事,
        # 跟随只在"它还在跑"时才需要。
        #   /agent view <id>     兼容别名，同静态快照
        #   /agent watch <id>    显式实时跟随（上面的 watch 分支）
        #   /agent log <id> [N]  全文不截断（上面的 log 分支）
        if looks_like_session_id(action):
            detail, limit = _flags(rest)
            await self._peek_or_focus(action, detail=detail, limit=limit)
            return
        if action == "view":
            _peek_sid_view = rest.split()[0] if rest.split() else ""
            if _peek_sid_view:
                detail, limit = _flags(rest)
                await self._peek_or_focus(_peek_sid_view, detail=detail, limit=limit)
                return

        if action in ("analyze", "explore", "build"):
            # ponytail P2: 原 "/analyze" 二次映射删除后, 子代理版经 /agent <role> 调用
            if rest:
                await AgentTools.call_agent(action, rest)
            else:
                print_error(f"请指定任务, 如: /agent {action} <任务>")
        elif action == "call":
            if rest:
                parts = rest.split(None, 1)
                if len(parts) >= 2:
                    agent_type, task = parts[0], parts[1]
                    await AgentTools.call_agent(agent_type, task)
                else:
                    print_error("格式错误，请使用: /agent call <AgentType> <任务>")
            else:
                print_error("请指定Agent类型和任务")
        else:
            # 不认识的 action 先单独提示, 再甩帮助 (甩整页是老毛病, 输入层漏字
            # 节进 action 时整页没法定位)。
            print_color(
                f"⚠️ /agent 不认识的动作: {action!r}"
                f"（输入里若混进了看不见的字符, 换个写法再试）",
                CliColors.YELLOW,
            )
            print_color("\n🦾 Agent管理", CliColors.CYAN)
            print_color("────────────────", CliColors.GRAY)
            print_color("/agent - 看最近一个子代理（最省事）", CliColors.WHITE)
            print_color("/agent list - 最近子代理列表（带序号）", CliColors.WHITE)
            print_color("/agent 1 - 看列表里第 1 个", CliColors.WHITE)
            print_color("/agent <id> - 静态翻查某子代理 (--full 原文 / --limit N)", CliColors.WHITE)
            print_color("/agent enter <id|序号> - 切入子代理会话，接着它的上下文继续干", CliColors.WHITE)
            print_color("/agent exit - 从子代理视角回到主会话", CliColors.WHITE)
            print_color("/agent watch <id> - 切进子代理视角实时跟随 (Ctrl-C 退视角)", CliColors.WHITE)
            print_color("/agent log <id> [N] - 一次性看最近 N 条完整流水 (不截断)", CliColors.WHITE)
            print_color("/agent call <Agent> <任务> - 调用Agent执行任务", CliColors.WHITE)

    # ──────────────────────────────────────────────
    # /agent enter · /agent exit — 切入子代理会话（接管输入框）
    # ──────────────────────────────────────────────

    async def _enter_subagent(self, raw: str):
        """切进子代理会话 —— 接管输入框, 敲的字进它的上下文继续执行。

        与 `/agent watch`（只读跟随）的分水岭:
          · watch = 你只是看客, 它跑完就停, 你敲字还是进主代理;
          · enter = 你就是这个子会话的输入方, 它读过的东西都在, 接着往下干。

        实现走**已有**的 `/switch` 通道 (session_id + chat_history 回灌) —— 子代理
        的 72 条流水本来就在 messages 表里, 不需要新建任何数据结构。
        唯一新增的是内存标记 `cli.subagent_focus`, 供 TUI 底栏画 `⛨ sub xxxxxxxx`。

        2026-10-30 对齐 OpenCode「点进去 = 它的完整对话流」:
          · REPL + 在跑  → 复用 watch_subagent 从头铺全量流水并实时跟随
            (终态自动停; Ctrl-C 只停跟随, 人留在子会话可接着对话);
          · 终态 / 单命令模式(cli.noninteractive) → 只铺已有流水快照
            (工具流水也给人看, 不再是「── 上次对话 ──」折叠摘要), 不轮询防卡死。
        """
        from cli.agent_peek import looks_like_index, resolve_recent

        target = (raw or "").strip()
        if not target:
            target = resolve_recent("1") or ""
            if not target:
                print_warning("没有可切入的子代理（先 /agent list 看看）")
                return
        elif looks_like_index(target):
            _r = resolve_recent(target)
            if not _r:
                print_warning(f"序号 {target} 越界（先 /agent list 看列表）")
                return
            target = _r

        from cli.subagent_view import resolve_inner_session
        sid = resolve_inner_session(target)
        if not sid:
            print_warning(f"找不到子代理会话: {raw!r}")
            return

        # 拿它自己的档案 (parent/state/task/读写) —— 只读内存+JSON 快照
        sess = None
        try:
            from core.multi_agent_v2.agents.subagent.types import get_session_manager
            sess = get_session_manager().get(sid)
        except Exception:
            sess = None
        parent = str(getattr(sess, "parent_session_id", "") or "")
        state = str(getattr(sess, "state", "") or "")
        task = str(getattr(sess, "task_description", "") or "")
        _partial = (getattr(sess, "metadata", None) or {}).get("partial") or {}
        n_read = len([p for p in (_partial.get("did_read") or []) if str(p).strip()])
        n_write = len([p for p in (_partial.get("did_write") or []) if str(p).strip()])

        # 走既有 /switch 通道切会话 + 回灌历史
        if not self._switch_to(sid):
            return

        # 记视角 (TUI 底栏 + 标题都读这个)
        try:
            self.cli.subagent_focus = {
                "session_id": sid, "parent": parent,
                "state": state, "task": task,
            }
        except Exception:
            pass

        print_success(
            f"⛨ 已切入子代理会话 {sid}"
            + (f"（parent {parent}）" if parent else "")
            + (f" · {state}" if state else "")
            + (f"\n  · 任务: {task[:60]}" if task else "")
            + f"\n  · 上下文: 它的流水已回灌（读 {n_read} / 写 {n_write}）"
            + "\n  · 继续敲字 = 在这个会话里接着执行（它读过的不必重读）"
            + ("\n  · 回主会话: /agent exit"
               if parent else "\n  · 回主会话: /switch <主会话 id>")
        )

        # ── 对齐 OpenCode: 切进去看到它的完整对话流, 在跑就跟实时 ──
        from cli.subagent_view import _TERMINAL_STATES, _subagent_state
        cur = _subagent_state(sid) or state
        running = bool(cur) and cur not in _TERMINAL_STATES
        if running and not getattr(self.cli, "noninteractive", False):
            from cli.subagent_view import watch_subagent
            print_info("  ── 它还在跑: 铺开完整流水并实时跟随"
                       "（Ctrl-C 停跟随, 人留在这个会话）──")
            try:
                await watch_subagent(sid)
            except KeyboardInterrupt:
                print_info("  —— 已停止跟随；它继续跑, 可接着对话或 /agent exit 回主会话")
        else:
            from cli.subagent_view import print_transcript_once
            print_transcript_once(sid, limit=40, full=False)
            if running:
                print_info(f"  · 它还在跑（{cur}）— 实时看: /agent watch {sid}")

    async def _exit_subagent(self):
        """从子代理视角回到父会话（`/agent exit`）。"""
        focus = getattr(self.cli, "subagent_focus", None) or {}
        parent = str((focus or {}).get("parent", "") or "")
        if not parent:
            print_info("当前不在子代理视角（无需退出）")
            return
        if not self._switch_to(parent):
            return
        try:
            self.cli.subagent_focus = None
        except Exception:
            pass
        print_success(f"◇ 已回到主会话 {parent}（子代理会话原样保留，可再 /agent enter 回去）")

    def _switch_to(self, sid: str) -> bool:
        """切到指定会话（复用 SessionHandler.handle_switch，含历史回灌）。

        返回 True/False = 是否切成功。测试环境没有 session_handler 时回落
        最小实现（直接改 cli.session_id + 用线程库回灌历史）。
        """
        sid = str(sid or "").strip()
        if not sid:
            return False
        handler = getattr(self.cli, "session_handler", None)
        if handler is not None:
            try:
                from cli.command_parser import CommandType, ParsedCommand

                pc = ParsedCommand()
                pc.command_type = getattr(CommandType, "SWITCH", CommandType.UNKNOWN)
                pc.action = sid
                pc.remaining = ""
                handler.handle_switch(pc)
            except Exception as e:  # noqa: BLE001 — 切换失败要说人话, 不炸 REPL
                print_error(f"切换会话失败: {e}")
                return False
            return str(getattr(self.cli, "session_id", "") or "") == sid

        # 回落: 无 SessionHandler (精简/测试环境)
        try:
            from core.conversation_threads import ConversationThreadManager, load_thread_messages

            mgr = ConversationThreadManager()
            resolved, _ = mgr.resolve_session_id(sid)
            if resolved is None:
                mgr.switch_to(sid, load_history=False)
            else:
                sid = resolved
                mgr.switch_to(sid, load_history=False)
            self.cli.session_id = sid
            msgs = load_thread_messages(sid, limit=200, db=mgr._db, tail=True)
            self.cli.chat_history = [
                {"role": m["role"], "content": m["content"]} for m in msgs
            ]
        except Exception as e:  # noqa: BLE001
            print_error(f"切换会话失败: {e}")
            return False
        return True

    async def _watch_subagent(self, session_id: str):
        """子代理视角：实时跟随它的流水，终态自动停，Ctrl-C 只退视角不关 CLI。

        搬自另一条线 simplify-subagent-handoff（subagent_view.watch_subagent）。
        """
        from cli.subagent_view import watch_subagent, resolve_inner_session
        sid = resolve_inner_session(session_id)
        print_info(f"进入子代理视角: {sid}（Ctrl-C 退出视角，不影响它继续跑）")
        try:
            await watch_subagent(sid)
        except KeyboardInterrupt:
            print_info("已退出子代理视角")

    def _log_subagent(self, raw: str):
        """一次性回看最近 N 条流水（不截断，供人工排查）。"""
        from cli.subagent_view import print_transcript_once, resolve_inner_session

        parts = str(raw or "").split()
        if not parts:
            print_error("用法: /agent log <id> [条数]")
            return
        limit = 60
        if len(parts) > 1:
            try:
                limit = max(1, min(int(parts[1]), 500))
            except (TypeError, ValueError):
                print_warning(f"条数看不懂: {parts[1]!r}，按默认 {limit} 条")
        print_transcript_once(resolve_inner_session(parts[0]), limit=limit, full=True)

    # ──────────────────────────────────────────────
    # /review
    # ──────────────────────────────────────────────

    async def handle_review(self, parsed_cmd: ParsedCommand):
        """处理审查命令"""
        action = parsed_cmd.action.lower() if parsed_cmd.action else ""

        from cli.review_tools import ReviewTools

        if action == "code":
            file_path = parsed_cmd.remaining.strip()
            if file_path:
                await ReviewTools.review_code(file_path)
            else:
                print_error("请指定文件路径，如: /review code main.py")
        elif action == "security":
            command = parsed_cmd.remaining.strip()
            if command:
                await ReviewTools.security_scan(command)
            else:
                print_error("请指定命令，如: /review security 'rm -rf /'")
        else:
            print_color("\n🔍 代码审查", CliColors.CYAN)
            print_color("────────────────", CliColors.GRAY)
            print_color("/review code <file> - 审查代码质量", CliColors.WHITE)
            print_color("/review security <command> - 安全扫描", CliColors.WHITE)

    # ──────────────────────────────────────────────
    # /config
    # ──────────────────────────────────────────────

    async def handle_config(self, parsed_cmd: ParsedCommand):
        """处理配置命令"""
        action = parsed_cmd.action.lower() if parsed_cmd.action else ""

        from cli.config_tools import ConfigTools

        if action == "show":
            await ConfigTools.show_config()
        elif action == "set":
            remaining = parsed_cmd.remaining.strip()
            if remaining:
                parts = remaining.split(None, 1)
                if len(parts) >= 2:
                    key, value = parts[0], parts[1]
                    await ConfigTools.set_config(key, value)
                else:
                    print_error("格式错误，请使用: /config set <key> <value>")
            else:
                print_error("请指定配置项和值")
        else:
            print_color("\n⚙️ 配置管理", CliColors.CYAN)
            print_color("────────────────", CliColors.GRAY)
            print_color("/config show - 显示当前配置", CliColors.WHITE)
            print_color("/config set <key> <value> - 设置配置项", CliColors.WHITE)

    # ──────────────────────────────────────────────
    # /plugin
    # ──────────────────────────────────────────────

    async def handle_plugin(self, parsed_cmd: ParsedCommand):
        """处理插件命令"""
        action = parsed_cmd.action.lower() if parsed_cmd.action else ""

        from cli.plugin_tools import PluginTools

        if action == "list":
            await PluginTools.list_plugins()
        elif action == "reload":
            # 热重载: 重扫插件目录 + 载入全部在册插件, 不重启当场生效
            # (逻辑收进 PluginTools.reload_plugins, 便于守卫测试直接驱动)
            from core.multi_agent_v2.tools.tool_registry import get_tool_registry
            res = PluginTools.reload_plugins(get_tool_registry())
            print_success(
                f"◇ 插件热重载: 发现 {res.get('total', 0)} 个, "
                f"启用 {len(res.get('activated', []))}, "
                f"停用 {len(res.get('deactivated', []))} — 当场生效")
            if res.get("mcp_failed"):
                print_warning(f"  ⚠ MCP 未连接: {', '.join(res['mcp_failed'])}")
        elif action == "create":
            name = parsed_cmd.remaining.strip()
            if name:
                await PluginTools.create_plugin(name)
            else:
                print_error("请指定插件名称，如: /plugin create my-plugin")
        else:
            # 打开插件管理弹框 → 提交后当场生效 (活单例), 不再"下次会话"
            from cli import tui_bridge
            from cli.plugin_picker import show_plugin_picker, apply_plugin_live, _get_enabled_set
            old = _get_enabled_set()
            try:
                # 多选弹窗 (curses_checklist) 是同步 UI: 全屏 TUI 下必须丢 worker
                # 线程 (UI 由循环线程画); 非 TUI 会话 maybe_offload 直接同步执行
                changed = await tui_bridge.maybe_offload(show_plugin_picker)
            except Exception as e:
                print_error(f"插件管理出错: {e}")
                return
            if not changed:
                print_info("未做改动, 当前启用: " + (", ".join(sorted(old)) or "(无)"))
                return
            new = _get_enabled_set()
            print_success("插件配置已更新, 正在当场生效…")
            try:
                res = await apply_plugin_live(old, new)
                if res["loaded"]:
                    print_success(f"  ✓ 已启用并当场加载: {', '.join(res['loaded'])}")
                if res["unloaded"]:
                    print_success(f"  ✓ 已停用并当场卸载: {', '.join(res['unloaded'])}")
                if res["mcp_failed"]:
                    print_warning(f"  ⚠ MCP 未连接成功(可稍后 /mcp 重试): {', '.join(res['mcp_failed'])}")
                print_success(f"  当前生效插件: {', '.join(sorted(new)) or '(无)'} — 本次会话已即时更新")
            except Exception as e:
                print_warning(f"当场生效失败 ({e}), 已保存配置, 下次启动将生效")

    # ──────────────────────────────────────────────
    # /model
    # ──────────────────────────────────────────────

    async def handle_model(self, parsed_cmd: ParsedCommand):
        """处理模型切换命令 — 弹窗式选择器"""
        from cli.model_picker import show_model_picker, async_model_switch

        action = parsed_cmd.action.strip() if parsed_cmd.action else ""

        if action.startswith("--"):
            from cli.model_picker import get_model_info
            info = get_model_info()
            print_info(f"当前提供商: {info['provider']}")
            print_info(f"可用模型: {', '.join(info['models'])}")
            print_info("使用 /model <模型名> 切换模型，或直接输入 /model 打开选择器")
            return

        if action == "add":
            # /model add — 交互收集 → 生成用户插件骨架 (pt 模型面板按 'a' 也走这里)
            # 一串同步 input(): 全屏 TUI 必须丢 worker 线程等输入行, 否则冻界面
            from cli import tui_bridge
            from cli.model_picker import _launch_add_provider
            await tui_bridge.maybe_offload(_launch_add_provider)
            return

        if action:
            success = await async_model_switch(action)
            if not success:
                print_error("模型切换失败")
            return

        # /model 无参数 — 打开弹窗选择器; 选中即调 async_model_switch
        # (P0-1: 持久化 + 同步热切换 LLM 后端, 本次会话即时生效)
        result = await show_model_picker()
        if result:
            success = await async_model_switch(result)
            if success:
                print_success(f"模型已切换为: [bold green]{result}[/bold green]")
            else:
                print_error(f"模型 {result} 切换失败 (档案不可达或保存失败)")
        else:
            print_warning("未切换模型")
