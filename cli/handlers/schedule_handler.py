"""cli/handlers/schedule_handler.py — /schedule 命令处理器。

/schedule add <cron|interval|date> <表达式> <任务>   新建定时任务
  例: /schedule add cron "0 9 * * *" 每天早上九点写日报
      /schedule add interval 3600 每小时检查一次
      /schedule add date 2026-12-25T09:00:00 圣诞节提醒
/schedule list                          列出全部计划
/schedule remove <id>                   删除计划
/schedule enable <id> <on|off>          启用/禁用计划

后台调度默认关（XIAOLEI_SCHEDULER=1 开），仅落盘计划；API/CLI 均可增删改。
严禁在本模块 import cli 的上层包（cli → api 单向依赖，此处仅 import api.scheduler）。
"""

from __future__ import annotations

import shlex

from cli.colors import print_error, print_info, print_success, print_warning
from api.scheduler import scheduler

__all__ = ["handle_schedule"]

_USAGE = (
    "用法:\n"
    "  /schedule add <cron|interval|date> <表达式> <任务>   新建定时任务\n"
    "      cron:    /schedule add cron \"0 9 * * *\" 每天早上九点写日报\n"
    "      interval:/schedule add interval 3600 每小时检查一次\n"
    "      date:    /schedule add date 2026-12-25T09:00:00 圣诞节提醒\n"
    "  /schedule list                                            列出全部计划\n"
    "  /schedule remove <id>                                     删除计划\n"
    "  /schedule enable <id> <on|off>                            启用/禁用计划\n"
)


def _short(sid: str) -> str:
    return sid[:8]


def handle_schedule(parsed_cmd, cli) -> None:
    action = (getattr(parsed_cmd, "action", "") or "").strip()
    if not action:
        print_warning(_USAGE)
        return
    try:
        tokens = shlex.split(action)
    except ValueError as e:
        print_error(f"参数解析失败: {e}")
        print_warning(_USAGE)
        return
    if not tokens:
        print_warning(_USAGE)
        return
    sub = tokens[0].lower()
    rest = tokens[1:]

    if sub == "add":
        _handle_add(rest)
    elif sub == "list":
        _handle_list()
    elif sub == "remove":
        _handle_remove(rest)
    elif sub == "enable":
        _handle_enable(rest)
    else:
        print_warning(_USAGE)


def _handle_add(tokens):
    if len(tokens) < 3:
        print_warning("缺少参数：" + _USAGE.splitlines()[1])
        return
    trigger, expr, task = tokens[0], tokens[1], " ".join(tokens[2:])
    if trigger not in ("cron", "interval", "date"):
        print_error(f"未知触发器: {trigger}（应为 cron/interval/date）")
        print_warning(_USAGE)
        return
    try:
        sid = scheduler.add_schedule(trigger=trigger, expr=expr, task=task)
    except ValueError as e:
        print_error(str(e))
        return
    print_success(f"已添加定时计划 id={_short(sid)} trigger={trigger} expr={expr}")
    print_info(f"任务: {task}")


def _handle_list():
    scheds = scheduler.list_schedules()
    if not scheds:
        print_info("暂无定时计划。")
        return
    lines = ["定时计划列表:"]
    for s in scheds:
        status = "done" if s.get("done") else ("enabled" if s.get("enabled") else "disabled")
        lines.append(
            f"  {_short(s['id'])}  {s.get('trigger'):<7} {s.get('expr'):<20} "
            f"{status:<8} 次数={s.get('run_count',0)} 下次={s.get('next_run') or '-'}"
        )
    print_info("\n".join(lines))


def _handle_remove(tokens):
    if not tokens:
        print_warning("用法: /schedule remove <id>")
        return
    ok = scheduler.remove_schedule(tokens[0])
    if ok:
        print_success(f"已删除计划 {tokens[0]}")
    else:
        print_error(f"计划不存在: {tokens[0]}")


def _handle_enable(tokens):
    if len(tokens) < 2:
        print_warning("用法: /schedule enable <id> <on|off>")
        return
    want = tokens[1].lower() in ("on", "1", "true", "yes", "enable")
    ok = scheduler.enable_schedule(tokens[0], want)
    if ok:
        print_success(f"计划 {tokens[0]} 已 {'启用' if want else '禁用'}")
    else:
        print_error(f"计划不存在: {tokens[0]}")
