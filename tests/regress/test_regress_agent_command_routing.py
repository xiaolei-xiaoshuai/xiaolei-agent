"""守卫: /task /explore /build 必须进各自的 handler, 不许静默 no-op。

## 现场 (2026-10-28 真机)

`python cli.py /task "1加1等于几？..."` → 只打 7 行初始化就退出, **一个字都没回**。

## 根因

`EnhancedCLI.handle_command` 的"本地处理"白名单没收录
`TASK_AGENT / EXPLORE_AGENT / ANALYZE_AGENT / BUILD_AGENT`, 于是它们掉进
smart_request 兜底分支; 而兜底传的是 `parsed_cmd.remaining` —— 对
`/task 查一下` 来说任务是放在 `action` 里的, `remaining` 是**空串** →
`handle_smart_request("")` 第一行 `if not request.strip(): return` → 纯静默。

## 契约

1. 四个子代理快捷命令必须路由到各自 handler
2. 兜底分支不许把命令型输入变成空串 (remaining 空时退到 action)
"""

import asyncio
from types import SimpleNamespace

import cli.enhanced_cli as ec


def test_agent_commands_reach_their_handlers():
    """`/task 查一下` 必须进 handle_task_subagent。

    2026-10-28 真机: `python cli.py /task "..."` 只打 7 行初始化就退出,
    一个字都没回。根因: `handle_command` 的"本地处理"白名单没收录
    TASK_AGENT / EXPLORE_AGENT / ANALYZE_AGENT / BUILD_AGENT, 于是它们掉进
    smart_request 兜底, 而兜底传的是 `parsed_cmd.remaining` —— 对 `/task 查一下`
    来说是**空串** → `handle_smart_request("")` 立刻 return → 纯静默。
    """
    from cli.command_parser import CommandParser

    calls = []

    class _Chat:
        async def handle_task_subagent(self, p):
            calls.append(("task", p.action))
        async def handle_explore_subagent(self, p):
            calls.append(("explore", p.action))
        async def handle_build_subagent(self, p):
            calls.append(("build", p.action))
        async def handle_analyze_subagent(self, p):
            calls.append(("analyze", p.action))
        async def handle_smart_request(self, text):
            calls.append(("smart", text))

    fake_self = SimpleNamespace(chat_handler=_Chat())
    parser = CommandParser()

    for cmd, expected in (("/task 查一下", "task"),
                          ("/explore 查一下", "explore"),
                          ("/build 写个脚本", "build")):
        calls.clear()
        asyncio.run(ec.EnhancedCLI.handle_command(fake_self, parser.parse(cmd)))
        assert calls and calls[0][0] == expected, (
            f"{cmd!r} 没有进 {expected} handler, 实际走了 {calls!r} —— "
            f"用户看到的就是「命令执行完没有任何回复」"
        )
        assert calls[0][1], f"{cmd!r} 传进 handler 的任务文本是空的"

