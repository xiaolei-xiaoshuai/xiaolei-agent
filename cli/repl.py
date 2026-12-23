"""REPL 主循环 — 统一的输入/输出事件循环

将 EnhancedCLI.run() 中的输入循环抽取为独立模块，
集成 Rich 样式化提示符、Tab 补全、模糊建议、状态栏。
"""

import asyncio
import os
from typing import TYPE_CHECKING, Optional

from cli.colors import _console, print_color, CliColors
from cli.prompt import get_styled_input
from cli.autocomplete import Completer
from cli.suggestions import suggest_and_render

if TYPE_CHECKING:
    from cli.enhanced_cli import EnhancedCLI


def _has_pt() -> bool:
    try:
        import prompt_toolkit  # noqa: F401
        return True
    except Exception:
        return False


# P0-1 CLI 补全: Tab 补全候选/描述并入插件注册的 cli 子命令 (boot_plugin_layer 通电后出现)
def _plugin_completer_commands() -> list:
    try:
        from core.plugin_registry import get_cli_plugin_commands
        return [f"/{n}" for n in sorted(get_cli_plugin_commands())]
    except Exception:
        return []


def _plugin_completer_help() -> dict:
    try:
        from core.plugin_registry import get_cli_plugin_command_help
        return {f"/{k}": v for k, v in get_cli_plugin_command_help().items()}
    except Exception:
        return {}


class REPL:
    """主事件循环 — 处理输入、补全、提示符渲染"""

    def __init__(self, cli_instance: "EnhancedCLI"):
        self.cli = cli_instance
        self.completer: Optional[Completer] = None
        self._pt_session = None
        # 空输入连击计数 (防 EOF 被吞成 "" 后空转烧 CPU; 见 run())
        self._empty_reads = 0
        self._empty_since = 0.0
        self._setup_completer()

    def _empty_reads_spinning(self, threshold: int = 200, window: float = 2.0) -> bool:
        """这次空输入是否属于"死循环空转" (同一时间窗内空读次数爆炸)？

        人按空回车最快也就每秒十几次; 2 秒 200 次只可能是输入源断了。
        """
        import time as _time

        now = _time.monotonic()
        if self._empty_reads == 0:
            self._empty_since = now
        self._empty_reads += 1
        return self._empty_reads >= threshold and (now - self._empty_since) <= window

    # ── 输入源 (常驻 pt 优先, 非 TTY 降级 Rich input()) ──────────────────

    async def _read_line(self) -> str:
        """一行输入: 常驻 prompt_toolkit (随时弹面板) 优先, 降级 get_styled_input。

        面板交互 (ctrl+k / ctrl+o / /) 在 PTInputSession.get_input_async() 内完成,
        外层契约不变: 返回完整命令行 (含回填参数) 或 "" (取消/退出)。
        """
        from cli.pt_app import pt_input_enabled, PTInputSession
        if pt_input_enabled(self.cli):
            if self._pt_session is None:
                self._pt_session = PTInputSession(self.cli)
                # pt 接管终端: 卸载 readline (与 prompt_toolkit 互斥, 否则双读终端)
                self.completer.uninstall()
                # 首次激活时打一行诊断 (stdout, 不影响后续渲染)
                print(f"[xiaolei] pt input active — / 弹命令面板 · ctrl+k 命令 · ctrl+o 模型 · ESC 收起", flush=True)
            try:
                return await self._pt_session.get_input_async()
            except EOFError:
                # C-d / 输入流结束 → 交给 run() 干净退出
                # (旧: 和 KeyboardInterrupt 一起吞成 "" → EOF 上空转烧 CPU)
                raise
            except KeyboardInterrupt:
                return ""
            except Exception as _e:
                # pt 渲染/输入异常 → 打诊断后降级 (避免面板渲染 bug 导致 REPL 死循环)
                import traceback
                print(f"[xiaolei] pt 输入异常 ({type(_e).__name__}: {_e}) — 降级 Rich input()",
                      flush=True)
                traceback.print_exc()
                # 本次及以后都走降级 (不再重试 pt, 避免反复崩)
                self._pt_session = None
                return get_styled_input(self.cli, raise_on_eof=True)
        else:
            # 降级路径: 打一行提示方便排查
            if not hasattr(self, '_pt_diag_done'):
                self._pt_diag_done = True
                import sys
                _ptk = "yes" if _has_pt() else "no"
                print(f"[xiaolei] pt input NOT active (prompt_toolkit={_ptk}, "
                      f"stdin_tty={sys.stdin.isatty()}, stdout_tty={sys.stdout.isatty()}, "
                      f"XIAOLEI_PT_INPUT={os.environ.get('XIAOLEI_PT_INPUT','')!r}) — 降级 Rich input()",
                      flush=True)
        return get_styled_input(self.cli, raise_on_eof=True)

    # ── 公开 API ──────────────────────────────────────────────────────────

    async def run(self):
        """运行主输入循环（替代 EnhancedCLI.run() 中的裸循环）"""
        from cli.pt_app import tui_enabled
        if tui_enabled(self.cli):
            # 全屏 TUI (2026-10-29): 整屏布局 + 输入框钉在底部, 输出进应用内日志窗口
            await self._run_tui()
            return

        self.cli.print_welcome()

        while self.cli.running:
            user_input = ""
            try:
                user_input = await self._read_line()
                if not user_input:
                    # 防"空转烧 CPU"兜底: 人敲空回车不会一秒两百下; 若短时间内
                    # 连续大量空读, 说明输入源已断 (某条路径把 EOF 吞成了 "")。
                    # 2026-10-20 真机实测: 旧实现 60 秒打出 50 万个提示符不退出。
                    if self._empty_reads_spinning():
                        print_color("\n👋 输入流已结束，退出", CliColors.BLUE)
                        self.cli.running = False
                        break
                    continue
                self._empty_reads = 0
                await self._dispatch(user_input)

            except KeyboardInterrupt:
                print_color("\n👋 再见！", CliColors.BLUE)
                self.cli.running = False
            except EOFError:
                # C-d / 管道读完: 干净退出 (与 shell 语义一致), 不再空转
                print_color("\n👋 再见！", CliColors.BLUE)
                self.cli.running = False
            except Exception as e:
                self._on_dispatch_error(e, user_input)

        # 清理
        self.completer.save_history()

    # ── 全屏 TUI 主循环 (OpenCode 式: app 常驻, 每行命令在 app 内执行) ──────

    async def _run_tui(self):
        """常驻整屏 app: 输入框固定在底部, stdout 收进上方日志窗口。"""
        from cli.pt_app import PTInputSession
        from cli import tui_bridge

        self.completer.uninstall()   # pt 接管终端, readline 必须让位

        session = PTInputSession(self.cli, persistent=True)
        self._pt_session = session
        session.install_output_bridge()   # 之后所有 print/_console 都进日志窗口
        # 2026-11-22 事件触发式外循环：把"往输入队列注一行"的能力挂到 cli，
        # 供 loop_trigger 把触发目录的文件转成 `/loop __tick__` 一行（与用户
        # 输入串行、复用现有排队提示）。未启用 watch 时这段零副作用。
        self.cli._loop_line_sink = session._submit_line
        try:
            from cli.loop_trigger import LoopTriggerService, _watch_enabled, trigger_dir
            if _watch_enabled():
                self._loop_trigger = LoopTriggerService(
                    trigger_dir(getattr(self.cli, "user_id", "default_user")),
                    session._submit_line,
                    user_id=getattr(self.cli, "user_id", "default_user"),
                )
                self._loop_trigger.start()
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning("loop 触发监听启动失败（非致命）: %s", e)
        app_task = asyncio.create_task(session.run_persistent())
        try:
            # 欢迎语也进日志窗口 (alt screen 一进来终端旧内容就不可见)
            try:
                self.cli.print_welcome()
            except Exception:
                pass
            while self.cli.running:
                line = await session.next_line()
                if line is None:          # C-d / 退出 → 收尾
                    break
                if not line.strip():
                    continue
                self._empty_reads = 0
                # 2026-11-17 防御: 循环开头强制清一次 _dispatch_task —
                # 上一条命令的 finally 若被 worker 线程吞掉 / 异常路径漏清,
                # 残留非 None 的 task 会让 _dispatch_running() 误判"执行中",
                # 新提交全被排队 → 死锁。这里清掉保证"空闲态"基准干净。
                session.set_dispatch_task(None)
                session.set_dispatch_task(asyncio.current_task())
                try:
                    await self._dispatch(line)
                except asyncio.CancelledError:
                    session.note("⏹ 已中断当前任务 (ctrl+c)")
                except KeyboardInterrupt:
                    session.note("⏹ 已中断当前任务 (ctrl+c)")
                except Exception as e:
                    self._on_dispatch_error(e, line)
                finally:
                    session.set_dispatch_task(None)
        finally:
            # 收尾: 停 loop 触发监听 → 关 app → 等它退出 → 还回 stdout/stderr
            try:
                _lt = getattr(self, "_loop_trigger", None)
                if _lt is not None:
                    _lt.stop()
            except Exception:
                pass
            try:
                session.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(app_task, timeout=5)
            except Exception:
                app_task.cancel()
            session.uninstall_output_bridge()
            try:
                tui_bridge.deactivate()
            except Exception:
                pass
            # 注意: 不调 completer.save_history() —— TUI 的历史由 prompt_toolkit
            # FileHistory 直接追加到同一个文件, readline 那份是启动时的旧快照,
            # 写回去会把本次会话新增的条目冲掉。

    def _on_dispatch_error(self, e: Exception, user_input: str) -> None:
        """统一异常处理 (旧循环 / TUI 循环共用): 记日志 + 对未知命令给建议。"""
        from cli.logging_system import log_error
        log_error(f"处理异常: {e}")
        if user_input and user_input.startswith("/"):
            suggest_and_render(user_input, self.completer)

    # ── 单行分发 (输入循环与全屏 TUI 共用) ──────────────────────────────────

    async def _dispatch(self, user_input: str) -> None:
        # 快捷命令（不要求 / 前缀）
        if user_input.lower() in ("exit", "quit", "q", "退出"):
            self.cli.handle_quit()
            return
        if user_input.lower() in ("help", "h", "帮助"):
            self.cli.handle_help()
            return

        # 自然语言：不作为命令处理
        if not user_input.startswith("/"):
            await self.cli.chat_handler.handle_smart_request(user_input)
            _console.print(f"[{CliColors.GRAY}]{'─' * 60}[/{CliColors.GRAY}]")
            return

        # 裸 / : 降级路径 (非 pt 模式) — curses 命令菜单
        # pt 模式下打 `/` 已在面板里完成, user_input 会是 "/cmd " 不会命中此分支
        if user_input.strip() == "/" and self._pt_session is None:
            from cli.command_menu import handle_bare_slash
            result = handle_bare_slash(self.cli)
            if result:
                parsed_cmd = self.cli.command_parser.parse(result)
                await self.cli.handle_command(parsed_cmd)
            return

        # 方案C: /feedback 命令直接识别（不走 command_parser）
        if user_input.strip().lower().startswith("/feedback"):
            await self.cli.chat_handler.handle_feedback(user_input)
            _console.print(f"[{CliColors.GRAY}]{'─' * 60}[/{CliColors.GRAY}]")
            return

        # 方案C 同款: /patches 与 /restore 直接识别（不走 command_parser）
        # 2026-10-19: 写文件"撤销备份"的查看/回滚入口。逻辑全在 core.patches,
        # 渲染在 cli.handlers.patch_handler。
        # 之所以先拦在 REPL 层: 注册成一等命令要改 cli/command_parser.py
        # (CommandType + COMMAND_MAP + COMMAND_HELP) 与 cli/enhanced_cli.py
        # (去 smart_request 白名单 + handler_map), 而这两个文件当时正被
        # /switch 的未提交改动占着 —— 不碰在位改动。将来要升级成一等命令,
        # 把这两段删掉、按上面 5 处注册即可 (行为不变)。
        _strip = user_input.strip()
        if _strip == "/patches" or _strip.startswith("/patches "):
            from cli.handlers.patch_handler import handle_patches
            from cli.tui_bridge import maybe_offload
            await maybe_offload(lambda: handle_patches(_strip[len("/patches"):].strip()))
            _console.print(f"[{CliColors.GRAY}]{'─' * 60}[/{CliColors.GRAY}]")
            return
        if _strip == "/restore" or _strip.startswith("/restore "):
            from cli.handlers.patch_handler import handle_restore
            from cli.tui_bridge import maybe_offload
            await maybe_offload(lambda: handle_restore(_strip[len("/restore"):].strip()))
            _console.print(f"[{CliColors.GRAY}]{'─' * 60}[/{CliColors.GRAY}]")
            return

        # 命令模式
        parsed_cmd = self.cli.command_parser.parse(user_input)
        await self.cli.handle_command(parsed_cmd)

    # ── 内部方法 ───────────────────────────────────────────────────────────

    def _setup_completer(self):
        """初始化 Tab 补全器"""
        parser = self.cli.command_parser
        self.completer = Completer(
            # P0-1 CLI 补全: Tab 候选 + 描述并入插件注册的 cli 子命令 (启动通电后才出现)
            get_commands_fn=lambda: list(parser.COMMAND_MAP.keys())
                + _plugin_completer_commands(),
            get_help_fn=lambda: {**dict(parser.COMMAND_HELP), **_plugin_completer_help()},
        )
        self.completer.install()
