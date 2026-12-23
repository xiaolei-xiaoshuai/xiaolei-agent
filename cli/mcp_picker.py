"""MCP 管理 TUI 面板 — curses 两级交互 (上下选 + Enter 进入详情 + 开/关/删), 非 TTY 降级文本.

用户定调 (2026-10-22): 进 /mcp 弹框 → 列 MCP server → 上下键选 → Enter 进入详情 →
对选中 server 做 开(smart_connect) / 关(disconnect+撤插件) / 删(删任何来源含 bundled)。
引擎复用 cli/curses_ui.py (curses_single_select + curses_radiolist), 与 /plugin、/model 同款。

数据来源:
  - 在册表 = mcp_client.list_servers() (哪些已配置进连接池)
  - 已连接 = awesome_mcp_manager.get_connected_servers()
  - 插件来源 = PluginManager.get_mcp_servers() (source_plugin 决定 开/关/删 走哪条路)
  - 自定义插件目录 = ~/.xiaolei/plugins/<name>/ (register 生成的标准插件)

开/关/删 语义:
  开 = _authorized_smart_connect (带 mcp_server_access 权限闸)
  关 = disconnect + pm.deactivate(source_plugin) (撤出插件注册面, 保留活单例同步)
  删 = 删任何来源 (user 删插件目录, bundled 走 pm.deactivate + 提示 git)
"""
import sys
from typing import Dict, List, Optional

from cli.colors import CliColors, print_color, print_error, print_success, print_warning
from cli.command_parser import ParsedCommand


# ── 数据收集 ──────────────────────────────────────────────────────

def _mcp_source_map() -> Dict[str, Dict[str, str]]:
    """server 名 → {source_plugin, command_or_url, source, manifest_desc}"""
    out: Dict[str, Dict[str, str]] = {}
    try:
        from core.plugin_registry import get_plugin_manager
        pm = get_plugin_manager()
        pm.discover(force=True)
        manifests = pm.discover()
        for name, reg in pm.get_mcp_servers().items():
            man = manifests.get(reg.source_plugin)
            out[name] = {
                "source_plugin": reg.source_plugin,
                "command_or_url": reg.command or reg.url,
                "source": getattr(man, "source", "user") if man else "user",
                "manifest_desc": getattr(man, "description", "") if man else "",
            }
    except Exception:
        pass
    return out


async def _collect_rows() -> List[Dict]:
    """组装 server 行: 在册表 ∪ 已连接 ∪ 插件注册, 每行带 状态/来源/命令。"""
    from core.mcp.awesome_mcp_manager import awesome_mcp_manager
    from core.mcp.mcp_client import mcp_client

    connected = set(awesome_mcp_manager.get_connected_servers())
    try:
        configured = set(await mcp_client.list_servers())
    except Exception:
        configured = set()
    plugin_map = _mcp_source_map()

    names: List[str] = sorted(configured | connected | set(plugin_map.keys()))
    rows: List[Dict] = []
    for n in names:
        src = plugin_map.get(n, {})
        status = "已连接" if n in connected else ("在册" if n in configured else "已注册")
        label = f"{n}  [{status}]"
        if src.get("source_plugin"):
            label += f"  ← {src['source_plugin']}"
        rows.append({
            "name": n,
            "status": status,
            "source": src.get("source", ""),
            "source_plugin": src.get("source_plugin", ""),
            "command": src.get("command_or_url", ""),
            "label": label,
        })
    return rows


def _row_lines(rows: List[Dict]) -> List[str]:
    """给 curses 引擎的显示行 (上下选 + / 过滤都按它)。"""
    return [r["label"] for r in rows]


# ── 开/关/删 动作 ─────────────────────────────────────────────────

async def _action_open(cli, server_name: str) -> str:
    """开 = smart_connect (带权限闸)。

    2026-10-23 修: 旧版第一行 import 了不存在的模块级 _authorized_smart_connect
    (那是 McpHandler 的方法, 非模块函数) → ImportError 被 run_mcp_tui 外层 except
    吞掉 → 点"开启"完全没反应。改用下方已 import 的 _mcp_connect_authorized。
    """
    from cli.handlers.mcp_handler import _mcp_connect_authorized
    authorized = await _mcp_connect_authorized(server_name)
    if not authorized:
        return f"❌ {server_name} 连接被拒绝 (权限 mcp_server_access), 未发起连接"
    from core.mcp.awesome_mcp_manager import awesome_mcp_manager
    result = await awesome_mcp_manager.smart_connect(server_name)
    if result and result.get("success"):
        return f"✅ 已连接 {server_name}"
    return f"❌ 连接 {server_name} 失败: {(result or {}).get('message', '未知')}"


async def _action_close(cli, server_name: str) -> str:
    """关 = disconnect + 撤出插件 (pm.deactivate source_plugin)。"""
    from core.mcp.awesome_mcp_manager import awesome_mcp_manager
    msg = []
    try:
        ok = await awesome_mcp_manager.disconnect_server(server_name)
        msg.append("✅ 已断开" if ok else "⚠️ 断开失败(可能本就未连)")
    except Exception as e:
        msg.append(f"⚠️ 断开异常: {e}")
    # 撤出插件注册面 (若该 server 来自插件)
    src = _mcp_source_map().get(server_name, {})
    if src.get("source_plugin"):
        try:
            from core.plugin_registry import get_plugin_manager
            pm = get_plugin_manager()
            pm.deactivate(src["source_plugin"])
            msg.append(f"已撤出插件 {src['source_plugin']}")
        except Exception as e:
            msg.append(f"撤插件异常: {e}")
    return " | ".join(msg)


async def _action_delete(cli, server_name: str) -> str:
    """删任何来源: user 删插件目录 + 撤插件; bundled 撤插件 (提示 git 找回)。"""
    import shutil
    src = _mcp_source_map().get(server_name, {})
    msg = []
    # 1) 断开连接
    try:
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager
        await awesome_mcp_manager.disconnect_server(server_name)
    except Exception:
        pass
    # 2) 撤出插件注册面
    if src.get("source_plugin"):
        try:
            from core.plugin_registry import get_plugin_manager
            get_plugin_manager().deactivate(src["source_plugin"])
        except Exception:
            pass
    # 3) user 通道 → 删插件目录; bundled 通道 → 只撤活单例 (不动仓库)
    if src.get("source") == "bundled":
        msg.append(f"⚠️ {server_name} 是 bundled 仓库插件, 已撤活单例 (仓库文件需 git 找回)")
    else:
        try:
            from core.paths import data_path
            pdir = data_path("plugins") / src.get("source_plugin", server_name)
            if (pdir / "plugin.yaml").exists():
                shutil.rmtree(pdir)
                msg.append(f"✅ 已删插件目录 {pdir}")
            else:
                msg.append("⚠️ 未找到插件目录, 仅撤活单例")
        except Exception as e:
            msg.append(f"删目录异常: {e}")
    # 4) 兼容清旧 json 存量
    try:
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager
        if awesome_mcp_manager.unregister_server(server_name):
            msg.append("已清旧 json 条目")
    except Exception:
        pass
    return " | ".join(msg)


# ── 详情面板 (第二级: 开 / 关 / 删 / 返回) ────────────────────────

_DETAIL_ACTIONS = [
    ("开启 (smart_connect)", "open"),
    ("关闭 (断开 + 撤插件)", "close"),
    ("删除 (删任何来源)", "delete"),
    ("← 返回列表", "back"),
]


def _detail_panel_curses(rows: List[Dict], idx: int, cli) -> Optional[str]:
    """第二级 curses 单选: 对 rows[idx] 做 开/关/删/返回。"""
    from cli.curses_ui import curses_single_select
    row = rows[idx]
    title = f"📡 {row['name']}  [{row['status']}]"
    if row.get("command"):
        title += f"\n   命令: {row['command']}"
    labels = [a[0] for a in _DETAIL_ACTIONS]
    choice = curses_single_select(title, labels, default_index=0, cancel_label="ESC 取消")
    if choice is None:
        return None
    action = _DETAIL_ACTIONS[choice][1]
    if action == "back":
        return "back"
    # 执行动作 (需 async, 由调用方 await; 这里返回动作名让调用方跑)
    return action


def _detail_panel_text(rows: List[Dict], idx: int, cli) -> Optional[str]:
    """非 TTY 降级: 编号文本选 开/关/删/返回。"""
    row = rows[idx]
    print_color(f"\n📡 {row['name']}  [{row['status']}]", CliColors.CYAN)
    if row.get("command"):
        print_color(f"   命令: {row['command']}", CliColors.GRAY)
    print_color("   操作:", CliColors.YELLOW)
    for i, (label, _) in enumerate(_DETAIL_ACTIONS):
        print_color(f"   {i + 1}. {label}", CliColors.WHITE)
    try:
        sel = input("  选择 [1-4] (q 返回): ").strip()
    except (EOFError, KeyboardInterrupt):
        return "back"
    if sel in ("q", ""):
        return "back"
    if sel.isdigit() and 1 <= int(sel) <= len(_DETAIL_ACTIONS):
        return _DETAIL_ACTIONS[int(sel) - 1][1]
    return "back"


# ── 一级面板: server 列表 → 进入详情 ─────────────────────────────

async def run_mcp_tui(cli) -> None:
    """两级 TUI: 一级列 server (上下+/过滤+Enter 进详情), 二级 开/关/删。

    非 TTY 降级为纯编号文本。循环直到用户 ESC 退出一级。
    """
    rows = await _collect_rows()
    if not rows:
        print_warning("没有在册的 MCP server (可 /mcp register 加一个)")
        return

    labels = _row_lines(rows)
    use_curses = sys.stdin.isatty() and sys.stdout.isatty()

    while True:
        if use_curses:
            try:
                from cli import tui_bridge
                from cli.curses_ui import curses_single_select
                # 全屏 TUI: 同步选择器必须丢 worker 线程 (UI 由循环线程画);
                # 非 TUI 会话 maybe_offload 直接同步执行, 行为不变
                idx = await tui_bridge.maybe_offload(
                    lambda: curses_single_select(
                        "📡 MCP 服务器 (↑↓ 选, / 过滤, Enter 进入详情, ESC 退出)",
                        labels, default_index=0, cancel_label="ESC/q 退出",
                        searchable=True))  # / 过滤默认按 items 本身, 不传 search_labels
            except Exception as e:
                print_warning(f"curses 不可用 ({e}), 降级文本")
                use_curses = False
                idx = None
        if idx is None:
            return
        # 进入详情 (二级同步面板同样 offload, 理由同上)
        from cli import tui_bridge
        _detail = _detail_panel_curses if use_curses else _detail_panel_text
        action = await tui_bridge.maybe_offload(lambda: _detail(rows, idx, cli))
        if action == "back" or action is None:
            continue  # 回一级再选 (ESC 已退出 curses_single_select → 一级循环外 return)
        # 执行动作
        msg = await _exec_action(action, rows[idx]["name"])
        print_color(f"\n  {msg}", CliColors.GREEN if "✅" in msg or "已撤" in msg
                    else CliColors.YELLOW)
        # 刷新列表 (开/关/删 后状态变了)
        rows = await _collect_rows()
        labels = _row_lines(rows)
        if idx >= len(rows):
            idx = 0


async def _exec_action(action: str, server_name: str) -> str:
    if action == "open":
        return await _action_open(None, server_name)
    if action == "close":
        return await _action_close(None, server_name)
    if action == "delete":
        return await _action_delete(None, server_name)
    return ""


# ── 接入 /mcp 子命令 ──────────────────────────────────────────────

async def mcp_tui_panel(parsed_cmd: ParsedCommand, cli) -> None:
    """/mcp tui (或裸 /mcp) 打开两级 curses 面板。"""
    await run_mcp_tui(cli)
