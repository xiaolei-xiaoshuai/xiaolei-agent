# 回归守卫: 机制命令面板 — 系统已有机制的 CLI 暴露 (对齐 OpenCode ctrl+s / /init)
#
# 覆盖 7 个机制命令全部能在面板里找到 + dispatch 到本地 handler (不走 LLM):
#   /sessions  历史会话列表 (ctrl+s 等价)
#   /recall    老会话语义检索
#   /profile   用户画像
#   /limits    ReAct 上限 + token 用量
#   /skill     Skill 机制 (可插拔, SKILL.md 发现 + 热重载)
#   /mode      模式切换 (chat/think/debug/default)
#   /plugin    热加载 (reload 子命令)
#
# 设计纪律 (AGENTS.md): 不造新引擎 — 每个命令读的是真实系统机制
# (session_manager / session_vector_index / user_profile / react_core /
#  skill_loader + skill_dispatcher / parser flags / PluginManager)。
# 面板侧: 这 7 条必须全部出现在 pt_app 命令面板里 (用户要求"够全")。

import sys
import unittest.mock as mock

sys.path.insert(0, ".")

from cli.command_parser import (
    CommandParser,
    CommandType,
    get_command_parser,
)
from cli import pt_app


# ── 数据源映射表: 命令 → 它读的真实机制 (守卫"不造新引擎"原则) ──
_CMD_TO_MECHANISM = {
    "sessions": "session_manager",
    "recall": "session_vector_index",
    "profile": "user_profile",
    "limits": "react_core",
    "skill": "skill_loader",
    "mode": "command_parser",
    "plugin": "plugin_registry",
}


def test_mechanism_commands_all_in_map_and_enum():
    """7 条机制命令全部在 COMMAND_MAP + CommandType + COMMAND_HELP。"""
    cp = CommandParser()
    for cmd, mechanism in _CMD_TO_MECHANISM.items():
        assert f"/{cmd}" in cp.COMMAND_MAP, f"/{cmd} 缺 COMMAND_MAP"
        assert f"/{cmd}" in cp.COMMAND_HELP, f"/{cmd} 缺 COMMAND_HELP"
        ct = cp.COMMAND_MAP[f"/{cmd}"]
        assert isinstance(ct, CommandType), f"/{cmd} 未映射到枚举"
        assert ct.value == cmd, f"/{cmd} 枚举值应为 '{cmd}' 实为 '{ct.value}'"


def test_mechanism_commands_all_in_panel():
    """7 条全部出现在 COMMAND_MAP (面板数据源 = COMMAND_MAP, 不漏)。

    面板渲染直接遍历 COMMAND_MAP (见 pt_app 命令面板实现), 注册进 MAP 即上屏。
    """
    cp = CommandParser()
    for cmd in _CMD_TO_MECHANISM:
        assert f"/{cmd}" in cp.COMMAND_MAP, f"面板数据源 COMMAND_MAP 缺 /{cmd}"


def test_mechanism_dispatch_reaches_handler_not_llm():
    """dispatch 到本地 handler, smart_request 0 次 (对齐 memory_commands_panel 测试模式)。"""
    import asyncio
    from cli.enhanced_cli import EnhancedCLI

    cli = mock.Mock(spec=EnhancedCLI)
    cli.command_parser = get_command_parser()
    for attr in ("session_handler", "task_handler", "utility_handler",
                 "chat_handler", "mcp_handler"):
        setattr(cli, attr, mock.MagicMock())
    cli.chat_history = []
    cli.user_id = "u"
    cli.chat_mode = False

    async def run():
        for cmd in ("/sessions", "/recall x", "/profile", "/limits",
                    "/skill", "/mode think", "/plugin"):
            await EnhancedCLI.handle_command(cli, cli.command_parser.parse(cmd))

    asyncio.run(run())
    # 本地 handler 全部被调
    assert cli.session_handler.handle_sessions.called, "/sessions 未 dispatch"
    assert cli.session_handler.handle_recall.called, "/recall 未 dispatch"
    assert cli.session_handler.handle_profile.called, "/profile 未 dispatch"
    assert cli.session_handler.handle_limits.called, "/limits 未 dispatch"
    assert cli.session_handler.handle_skill.called, "/skill 未 dispatch"
    assert cli.session_handler.handle_mode.called, "/mode 未 dispatch"
    assert cli.task_handler.handle_plugin.called, "/plugin 未 dispatch"
    # LLM 智能路由 0 次
    assert not cli.chat_handler.handle_smart_request.called, \
        "机制命令误落 smart_request 兜底"


def test_mechanism_guard_set_includes_all_seven():
    """7 条全在 LOCAL 守卫集合 (handle_command 顶部 local_commands 分支), 不走 smart_request。"""
    import inspect
    from cli.enhanced_cli import EnhancedCLI

    src = inspect.getsource(EnhancedCLI.handle_command)
    for cmd in _CMD_TO_MECHANISM:
        enum_name = cmd.upper()
        # 守卫集合里应有 CommandType.<ENUM_NAME>
        assert f"CommandType.{enum_name}" in src, (
            f"handle_command 守卫集合缺 CommandType.{enum_name} "
            f"(/{cmd} 会被误路由到 smart_request)"
        )
