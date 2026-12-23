"""MCP (Model Context Protocol) handler — all /mcp sub-commands."""

import logging
from typing import Any, Dict, List, Optional

from cli.colors import CliColors, print_color, print_error, print_success, print_warning
from cli.command_parser import ParsedCommand
from cli.logging_system import log_error, log_warning


# 2026-10-08 T2 (修发现①): /mcp connect 等 7 处 smart_connect 此前零权限闸
# (侦察: 本文件 grep permission = 0 命中), 权限拍是死代码。MCP 子进程连接
# 可执行任意本地命令, 属危险操作 → 发起连接前过 mcp_server_access 三态闸。
# unaskable_policy="allow" 保留 N5 语义: 非 TTY / 无回调 → None → 放行,
# 不误伤脚本化流程; 用户拒绝 / 超时 → 连接不发起 (零副作用)。
# 死文件 cli/mcp_handler.py (legacy MCPHandler) 本轮不动。
async def _mcp_connect_authorized(server_name: str):
    """mcp_server_access 权限闸。

    返回 True=放行(调用方可发起连接) / False=拒绝(调用方不得发起连接)。
    异常时放行(非致命, 与 unaskable_policy="allow" 语义一致)。
    """
    try:
        from core.services.permission_service import (
            PermissionType,
            get_permission_service,
        )

        granted = await get_permission_service().request_permission(
            PermissionType.MCP_SERVER_ACCESS,
            target=f"mcp:{server_name}",
            reason=f"连接 MCP 服务器 {server_name} (将启动子进程)",
            unaskable_policy="allow",
        )
    except Exception as e:
        log_warning(f"MCP 权限闸异常 (非致命, 放行): {e}")
        return True
    if not granted:
        print_error(
            f"MCP 服务器 {server_name} 连接被拒绝 (权限 mcp_server_access), "
            f"未发起连接。"
        )
    return bool(granted)


class McpHandler:
    """Handles all /mcp sub-commands."""

    def __init__(self, cli):
        self.cli = cli

    async def _authorized_smart_connect(self, server_name: str):
        """T2: 7 处连接点收敛到此单一闸后调用 smart_connect。"""
        authorized = await _mcp_connect_authorized(server_name)
        if not authorized:
            return {"success": False, "message": "permission_denied"}
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager
        return await awesome_mcp_manager.smart_connect(server_name)

    async def handle_mcp(self, parsed_cmd: ParsedCommand):
        """处理MCP命令 — 分派到各个子命令

        2026-10-22 /mcp 面板向插件单源收敛: 删除 6 个硬编码快捷连接
        (agency/fun/weather/calculator/file-ops/text-processing) — 它们连的
        精选库条目已删 (known_mcp_servers.json), smart_connect 必失败。
        自定义 server 统一经 ~/.xiaolei/plugins/ 目录注册 (MCP 单源),
        /mcp register 不再写 mcp_custom_servers.json 第二来源。
        """
        action = parsed_cmd.action.lower() if parsed_cmd.action else ""

        # 裸 /mcp (无子命令) → 直接开两级 TUI 面板 (上下选 → Enter 详情 → 开/关/删)
        if not action:
            await self.mcp_tui(parsed_cmd)
            return

        try:
            dispatcher = {
                "list": self.mcp_list_servers,
                "connect": self.mcp_connect,
                "disconnect": self.mcp_disconnect,
                "select": self.mcp_select,
                "tools": self.mcp_list_tools,
                "call": self.mcp_call_tool,
                "quick": self.mcp_quick_call,
                "status": self.mcp_status,
                "history": self.mcp_show_history,
                "register": self.mcp_register_server,
                "unregister": self.mcp_unregister_server,
                "custom": self.mcp_list_custom_servers,
                "tui": self.mcp_tui,
            }
            handler = dispatcher.get(action)
            if handler:
                await handler(parsed_cmd)
            else:
                print_error(f"未知MCP命令: {action}")
                self.show_mcp_help()
        except Exception as e:
            log_error(f"MCP操作失败: {e}")

    def show_mcp_help(self):
        """显示MCP命令帮助"""
        current = self.cli.current_mcp_server or "未选择"
        help_text = f"""
MCP命令使用帮助 (MCP 单一来源 = ~/.xiaolei/plugins/ 插件):

  /mcp list              - 列出 MCP 服务器 (已连接 / 已配置未连 / 可快速连接)
  /mcp connect <server>  - 连接指定的MCP服务器
  /mcp disconnect <server> - 断开MCP服务器连接
  /mcp select <server>   - 设置当前活动MCP服务器
  /mcp tools <server>    - 查看某服务器的工具
  /mcp call <server> <tool> [k=v ...]  - 调用指定服务器的工具
  /mcp quick <tool> [k=v ...]  - 快速调用当前服务器的工具
  /mcp register <server> --command <cmd> --args "..."  - 注册自定义MCP (写入插件)
  /mcp unregister <server>     - 注销自定义MCP (移除插件目录)
  /mcp custom            - 查看已注册的自定义MCP插件
  /mcp status            - 查看MCP连接状态
  /mcp history           - 查看MCP调用历史

当前服务器: {current}

示例:
  /mcp list
  /mcp connect filesystem
  /mcp tools filesystem
  /mcp quick read_file path=/tmp/a.txt
  /mcp register myserver --command npx --args "-y @my/mcp-server"
  /mcp unregister myserver
"""
        print_color(help_text, CliColors.WHITE)

    async def mcp_list_servers(self, parsed_cmd: ParsedCommand = None):
        """列出 MCP 服务器: 已连接 / 已配置未连接 / 可快速连接。

        2026-10-21 用户要求: 启动时不再刷 MCP 连接状态日志 (见
        cli/logging_system._McpBootNoiseFilter), 要看的"哪些连了、哪些没连、
        哪些能关"统一在这里看。
        """
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        print_color("\n📡 MCP 服务器列表:", CliColors.CYAN)
        print_color("  ─────────────────", CliColors.GRAY)

        servers = awesome_mcp_manager.get_connected_servers()

        if servers:
            print_color(f"\n  ✅ 已连接 ({len(servers)}):", CliColors.GREEN)
            for server in servers:
                print_color(f"     • {server}", CliColors.WHITE)
        else:
            print_color("\n  ⚪ 已连接: 无", CliColors.GRAY)

        # 配置里登记了但当前没连上的 —— 用户要的"哪些没连 / 哪些能关"
        idle: List[str] = []
        _conn = {str(s) for s in servers}
        try:
            from core.mcp.mcp_client import mcp_client
            configured = await mcp_client.list_servers()
            idle = [s for s in configured if str(s) not in _conn]
        except Exception:
            idle = []

        if idle:
            print_color(f"\n  ⏸ 已配置未连接 ({len(idle)}):", CliColors.YELLOW)
            for s in idle[:15]:
                print_color(f"     • {s}", CliColors.GRAY)
            if len(idle) > 15:
                print_color(f"     ...及 {len(idle) - 15} 个其他", CliColors.GRAY)

        try:
            available = awesome_mcp_manager.get_available_quick_connect()
        except Exception:
            available = []
        # 三段互斥: 已连上的不重复列, 已配置未连接的也不再塞进"可快速连接"
        _known = _conn | {str(s) for s in idle}
        available = [s for s in available if str(s) not in _known]
        if available:
            print_color(f"\n  📦 可快速连接 ({len(available)}):", CliColors.CYAN)
            for s in available[:10]:
                print_color(f"     • {s}", CliColors.WHITE)
            if len(available) > 10:
                print_color(f"     ...及 {len(available) - 10} 个其他", CliColors.GRAY)

        print_color(
            "\n  连上: /mcp connect <名字>   断开: /mcp disconnect <名字>"
            "   详情: /mcp status",
            CliColors.GRAY,
        )
        print()

    async def mcp_connect(self, parsed_cmd: ParsedCommand):
        """连接MCP服务器"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        server_name = parsed_cmd.remaining.strip()
        if not server_name:
            print_error("请指定服务器名称，如: /mcp connect filesystem")
            return

        print_color(f"\n🔗 正在连接MCP服务器: {server_name}...", CliColors.CYAN)
        result = await self._authorized_smart_connect(server_name)

        if result and result.get("success"):
            print_success(f"成功连接MCP服务器: {server_name}")
        else:
            print_error(f"连接MCP服务器失败: {server_name}")

    async def mcp_tui(self, parsed_cmd: ParsedCommand):
        """/mcp tui (及裸 /mcp) — 两级 curses 面板: 列 server → Enter 详情 → 开/关/删。

        2026-10-22 用户定调: 上下键选 + / 过滤 + Enter 进入详情 + 开(smart_connect)
        / 关(disconnect+撤插件) / 删(删任何来源含 bundled)。非 TTY 降级编号文本。
        """
        try:
            from cli.mcp_picker import run_mcp_tui
            await run_mcp_tui(self.cli)
        except Exception as e:
            log_error(f"MCP TUI 面板失败, 降级文本列表: {e}")
            await self.mcp_list_servers(parsed_cmd)

    async def mcp_list_tools(self, parsed_cmd: ParsedCommand):
        """列出MCP服务器的可用工具"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        server_name = parsed_cmd.remaining.strip()
        if not server_name:
            print_error("请指定服务器名称，如: /mcp tools filesystem")
            return

        print_color(f"\n📦 {server_name} 的可用工具:", CliColors.CYAN)
        tools = await awesome_mcp_manager.get_server_tools(server_name)

        if tools:
            for tool in tools:
                print_color(f"  - {tool}", CliColors.GREEN)
        else:
            print_warning(f"  {server_name} 没有可用工具或未连接")

    async def mcp_call_tool(self, parsed_cmd: ParsedCommand):
        """调用MCP工具"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        remaining = parsed_cmd.remaining.strip()
        if not remaining:
            print_error("请指定服务器和工具，如: /mcp call filesystem read_file")
            return

        parts = remaining.split()
        if len(parts) < 2:
            print_error("格式错误，请使用: /mcp call <server> <tool> [args]")
            return

        server_name = parts[0]
        tool_name = parts[1]
        kwargs = {}
        for part in parts[2:]:
            if "=" in part:
                key, value = part.split("=", 1)
                kwargs[key] = value

        print_color(f"\n🚀 调用 {server_name}.{tool_name}...", CliColors.CYAN)
        result = await awesome_mcp_manager.call_server_tool(server_name, tool_name, kwargs)

        if result:
            print_success("调用成功")
            print_color(f"结果:\n{result}", CliColors.WHITE)
        else:
            print_error("调用失败")

    async def mcp_disconnect(self, parsed_cmd: ParsedCommand):
        """断开MCP服务器连接"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        server_name = parsed_cmd.remaining.strip()
        if not server_name:
            print_error("请指定服务器名称，如: /mcp disconnect filesystem")
            return

        print_color(f"\n🔌 正在断开MCP服务器: {server_name}...", CliColors.CYAN)
        result = await awesome_mcp_manager.disconnect_server(server_name)

        if result:
            print_success(f"成功断开MCP服务器: {server_name}")
            if self.cli.current_mcp_server == server_name:
                self.cli.current_mcp_server = None
        else:
            print_error(f"断开MCP服务器失败: {server_name}")

    async def mcp_select(self, parsed_cmd: ParsedCommand):
        """设置当前活动MCP服务器"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        server_name = parsed_cmd.remaining.strip()
        if not server_name:
            print_error("请指定服务器名称，如: /mcp select filesystem")
            return

        servers = awesome_mcp_manager.get_connected_servers()
        if server_name in servers:
            self.cli.current_mcp_server = server_name
            print_success(f"已选择MCP服务器: {server_name}")
        else:
            print_error(f"未找到MCP服务器: {server_name}")
            print_warning(f"可用服务器: {', '.join(servers) if servers else '无'}")

    async def mcp_quick_call(self, parsed_cmd: ParsedCommand):
        """快速调用当前服务器的工具"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        if not self.cli.current_mcp_server:
            print_error("未选择当前MCP服务器")
            print_warning("请先使用 /mcp select <server> 或 /mcp agency")
            return

        remaining = parsed_cmd.remaining.strip()
        if not remaining:
            print_error("请指定工具名称，如: /mcp quick search query=hello")
            return

        parts = remaining.split()
        if len(parts) < 1:
            print_error("格式错误，请使用: /mcp quick <tool> [args]")
            return

        tool_name = parts[0]
        kwargs = {}
        for part in parts[1:]:
            if "=" in part:
                key, value = part.split("=", 1)
                kwargs[key] = value

        print_color(f"\n🚀 快速调用 {self.cli.current_mcp_server}.{tool_name}...", CliColors.CYAN)
        result = await awesome_mcp_manager.call_server_tool(
            self.cli.current_mcp_server, tool_name, kwargs
        )

        if result:
            print_success("调用成功")
            print_color(f"结果:\n{result}", CliColors.WHITE)
        else:
            print_error("调用失败")

    async def mcp_status(self, parsed_cmd: ParsedCommand = None):
        """查看MCP连接状态"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        print_color("\n📊 MCP连接状态:", CliColors.CYAN)
        print_color("────────────────", CliColors.GRAY)

        servers = awesome_mcp_manager.get_connected_servers()

        if servers:
            print_color(f"已连接服务器: {len(servers)}", CliColors.GREEN)
            for server in servers:
                status = "● 当前" if server == self.cli.current_mcp_server else "○"
                print_color(f"  {status} {server}", CliColors.WHITE)
        else:
            print_warning("  暂无已连接的MCP服务器")

        current = self.cli.current_mcp_server or "未选择"
        color = CliColors.CYAN if self.cli.current_mcp_server else CliColors.GRAY
        print_color(f"\n当前服务器: {current}", color)

    async def mcp_register_server(self, parsed_cmd: ParsedCommand):
        """注册自定义 MCP 服务器 (经插件目录, MCP 单源)。

        2026-10-22 收敛: 旧实现写 config/mcp_custom_servers.json (第二来源,
        不被 discover_all 热展开吃掉)。现改为生成 ~/.xiaolei/plugins/<name>/
        插件 (plugin.yaml + __init__.py register(ctx)), 与 webserver_mcp 同构 —
        下次 /mcp connect 或重启时经 PluginManager 注册, 全链路单一来源。
        """
        remaining = parsed_cmd.remaining.strip()
        if not remaining:
            print_error(
                '请提供服务器配置, 如: '
                '/mcp register myserver --command npx --args "-y @my/mcp"'
            )
            return

        parts = remaining.split()
        if len(parts) < 1:
            print_error("请至少提供服务器名称")
            return

        server_name = parts[0]
        command = None
        args = []
        env = {}
        description = ""

        i = 1
        while i < len(parts):
            if parts[i] == "--command" and i + 1 < len(parts):
                command = parts[i + 1]
                i += 2
            elif parts[i] == "--args" and i + 1 < len(parts):
                args_str = parts[i + 1]
                args = args_str.split()
                i += 2
            elif parts[i] == "--env" and i + 1 < len(parts):
                env_str = parts[i + 1]
                if "=" in env_str:
                    key, value = env_str.split("=", 1)
                    env[key] = value
                i += 2
            elif parts[i] == "--description" and i + 1 < len(parts):
                description = parts[i + 1]
                i += 2
            else:
                i += 1

        if not command:
            print_error("必须指定 --command 参数")
            return

        try:
            from core.paths import data_path
            user_plugins_dir = data_path("plugins")
            user_plugins_dir.mkdir(parents=True, exist_ok=True)
            plugin_dir = user_plugins_dir / server_name

            if (plugin_dir / "plugin.yaml").exists():
                print_error(f"插件 {server_name} 已存在 ({plugin_dir}), 先 /mcp unregister {server_name}")
                return

            plugin_dir.mkdir(parents=True)
            desc = description or f"Custom MCP server: {server_name}"
            (plugin_dir / "plugin.yaml").write_text(
                f"name: {server_name}\n"
                f"version: \"1.0.0\"\n"
                f"description: {desc}\n",
                encoding="utf-8",
            )
            env_lines = "\n".join(
                f'            "{k}": "{v}",' for k, v in (env or {}).items()
            )
            env_dict = f"{{\n{env_lines}\n        }}" if env else "{}"
            (plugin_dir / "__init__.py").write_text(
                '"""Custom MCP plugin (generated by /mcp register)."""\n\n'
                "def register(ctx):\n"
                "    ctx.register_mcp_server(\n"
                f'        name="{server_name}",\n'
                f'        command="{command} {" ".join(args)}",\n'
                f"        env={env_dict},\n"
                "    )\n",
                encoding="utf-8",
            )
            print_success(f"✅ 已注册 MCP 插件: {server_name}")
            print_color(f"   命令: {command} {' '.join(args)}", CliColors.GRAY)
            print_color(f"   位置: {plugin_dir}", CliColors.GRAY)
            # 2026-11-14 修正: 旧提示让用户 /mcp connect <server> —— 插件型 MCP 不在
            # smart_connect 的精选库里, 走那条一定"未找到", 是死路。真正生效路径是
            # 重启或 /plugin reload (discover(force=True) + set_enabled 当场注册)。
            print_color(
                f"\n💡 生效: /plugin reload（当场注册）或重启 xiaolei；"
                f"启动时 boot_plugin_layer 也会自动注册",
                CliColors.YELLOW,
            )
        except Exception as e:
            log_error(f"注册 MCP 插件失败: {e}")
            print_error(f"注册失败: {e}")

    async def mcp_unregister_server(self, parsed_cmd: ParsedCommand):
        """注销自定义 MCP 插件 (删 ~/.xiaolei/plugins/<name>/ 目录)。

        旧自定义 json (config/mcp_custom_servers.json) 里的条目也一并移除,
        防存量残留。"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        server_name = parsed_cmd.remaining.strip()
        if not server_name:
            print_error("请指定要注销的服务器名称, 如: /mcp unregister myserver")
            return

        try:
            from core.paths import data_path
            plugin_dir = data_path("plugins") / server_name
            removed = False
            if (plugin_dir / "plugin.yaml").exists():
                import shutil
                shutil.rmtree(plugin_dir)
                removed = True
                print_success(f"✅ 已删除 MCP 插件: {server_name}")

            # 兼容存量: 旧 json 里的条目
            legacy = awesome_mcp_manager.unregister_server(server_name)
            if legacy:
                print_success(f"✅ 同时移除旧 json 条目: {server_name}")
            if not removed and not legacy:
                print_error(f"❌ 注销失败: {server_name} 不是已注册的 MCP 插件")
        except Exception as e:
            log_error(f"注销 MCP 插件失败: {e}")
            print_error(f"注销失败: {e}")

    async def mcp_list_custom_servers(self, parsed_cmd: ParsedCommand = None):
        """列出自定义 MCP 插件 (~/.xiaolei/plugins/ 下注册的 MCP 插件)。"""
        try:
            from core.plugin_registry import get_plugin_manager
            pm = get_plugin_manager()
            pm.discover(force=True)
            mcp_regs = [
                r for r in pm.get_mcp_servers().values()
                if r.source_plugin
            ]
            # 按插件分组展示
            print_color("\n🔧 自定义 MCP 插件:", CliColors.CYAN)
            print_color("────────────────", CliColors.GRAY)
            shown = set()
            for reg in mcp_regs:
                if reg.source_plugin in shown:
                    continue
                shown.add(reg.source_plugin)
                print_color(f"  📦 {reg.source_plugin}", CliColors.GREEN)
                for r in mcp_regs:
                    if r.source_plugin == reg.source_plugin:
                        cmd = r.command or r.url or "(http)"
                        print_color(f"     • {r.name}: {cmd}", CliColors.GRAY)
                print()
            if not mcp_regs:
                print_warning("  暂无自定义 MCP 插件")
                print_color(
                    "\n💡 使用 /mcp register <name> --command <cmd> 注册新插件",
                    CliColors.YELLOW,
                )
        except Exception as e:
            log_error(f"列出自定义 MCP 插件失败: {e}")
            print_error(f"获取列表失败: {e}")

    def mcp_show_history(self, parsed_cmd: ParsedCommand = None):
        """显示MCP调用历史"""
        print_color("\n📜 MCP调用历史:", CliColors.CYAN)
        print_color("────────────────", CliColors.GRAY)

        if hasattr(self.cli, "mcp_history") and self.cli.mcp_history:
            for i, entry in enumerate(reversed(self.cli.mcp_history[-10:]), 1):
                print_color(f"  {i}. {entry['server']}.{entry['tool']}", CliColors.WHITE)
        else:
            print_warning("  暂无MCP调用历史")
