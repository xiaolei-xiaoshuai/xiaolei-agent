"""cli/handlers/webhook_handler.py — /webhook 命令处理器。

/webhook add <任务>              新建 webhook（外部 HTTP 触发该任务）
/webhook list                    列出全部 webhook
/webhook remove <id>             删除 webhook
/webhook enable <id> <on|off>    启用/禁用 webhook

实际触发由 API 请求驱动（POST /webhook/<id>），CLI 仅用于增删改 webhook 配置。
严禁在本模块 import cli 的上层包（cli → api 单向依赖，此处仅 import api.webhook）。
"""

from __future__ import annotations

from cli.colors import print_error, print_info, print_success, print_warning
from api.webhook import webhook_manager

__all__ = ["handle_webhook"]

_USAGE = (
    "用法:\n"
    "  /webhook add <任务>              新建 webhook（外部 HTTP 触发该任务）\n"
    "  /webhook list                    列出全部 webhook\n"
    "  /webhook remove <id>             删除 webhook\n"
    "  /webhook enable <id> <on|off>    启用/禁用 webhook\n"
)


def _short(wid: str) -> str:
    return wid[:8]


def handle_webhook(parsed_cmd, cli) -> None:
    action = (getattr(parsed_cmd, "action", "") or "").strip()
    if not action:
        print_warning(_USAGE)
        return
    tokens = action.split()
    if not tokens:
        print_warning(_USAGE)
        return
    sub = tokens[0].lower()
    rest = tokens[1:]

    if sub == "add":
        if not rest:
            print_warning("缺少参数：/webhook add <任务>")
            return
        wid = webhook_manager.add_webhook(task=" ".join(rest))
        print_success(f"已注册 webhook id={_short(wid)}")
        print_info(f"任务: {' '.join(rest)}")
    elif sub == "list":
        _handle_list()
    elif sub == "remove":
        if not rest:
            print_warning("用法: /webhook remove <id>")
            return
        ok = webhook_manager.remove_webhook(rest[0])
        if ok:
            print_success(f"已删除 webhook {rest[0]}")
        else:
            print_error(f"webhook 不存在: {rest[0]}")
    elif sub == "enable":
        if len(rest) < 2:
            print_warning("用法: /webhook enable <id> <on|off>")
            return
        want = rest[1].lower() in ("on", "1", "true", "yes", "enable")
        ok = webhook_manager.enable_webhook(rest[0], want)
        if ok:
            print_success(f"webhook {rest[0]} 已 {'启用' if want else '禁用'}")
        else:
            print_error(f"webhook 不存在: {rest[0]}")
    else:
        print_warning(_USAGE)


def _handle_list() -> None:
    whs = webhook_manager.list_webhooks()
    if not whs:
        print_info("暂无 webhook。")
        return
    lines = ["webhook 列表:"]
    for w in whs:
        status = "done" if w.get("done") else ("enabled" if w.get("enabled") else "disabled")
        lines.append(
            f"  {_short(w['id'])}  {status:<8} 触发={w.get('trigger_count', 0)} 任务={w.get('task')}"
        )
    print_info("\n".join(lines))
