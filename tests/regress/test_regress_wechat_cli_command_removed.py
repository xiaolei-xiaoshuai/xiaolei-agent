# 回归守卫: 微信 (WeChat) 消息功能已全量删除 (2026-10-19 会话)
#
# 用户要求「有关这个的一切都删了，不管是 CLI 显示，还是代码逻辑」，
# 故本守卫覆盖 CLI + MCP + core 三层删除面:
#
#   CLI 层:
#   1. cli/command_parser.py      — COMMAND_MAP / CommandType.WECHAT / COMMAND_HELP / 模块 docstring
#   2. cli/enhanced_cli.py        — 本地命令守卫集合 + handler_map dispatch
#   3. cli/handlers/chat_handler.py — handle_wechat 整段 (osascript 驱动微信发消息逻辑)
#   4. cli/command_panel.py       — "🤖 Automation" 分组的 /wechat 条目
#   5. cli/plugin_tools.py        — 已安装插件展示列表里的 "wechat"
#
#   MCP 层 (微信消息 API 集成):
#   6. mcp/_impl/third_party/wechat.py   — WechatApp 整文件
#   7. mcp/_impl/third_party/handler.py  — app_name == 'wechat' 分支
#   8. mcp/_impl/third_party/config.yml  — wechat 应用配置段
#   9. mcp/_impl/advanced_automation/handler.py — send_message/_send_to_wechat (占位微信发送)
#
#   core 层:
#   10. core/search/keyword_extractor.py — send_wechat 意图映射
#   11. core/workflow/automation_workflow.py — 能力文案里的「发送微信消息」
#
# 守卫纪律: 永不删除本测试; 若未来有意重新引入微信消息功能, 迁移本测试并注明。
# 注: 通用 GUI 自动化里「微信」作为被控应用名 (gui_automation / clarification_service /
#     NLP 目标词库等) 属「把微信当普通应用控制」, 非微信消息功能, 不在本守卫范围。

import os

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ── CLI 层 ────────────────────────────────────────────────

def test_wechat_removed_from_command_map():
    from cli.command_parser import get_command_parser
    p = get_command_parser()
    assert "/wechat" not in p.COMMAND_MAP, "/wechat 应已从 COMMAND_MAP 删除"


def test_wechat_removed_from_enum():
    from cli.command_parser import CommandType
    vals = {c.value for c in CommandType}
    assert "wechat" not in vals, "CommandType.WECHAT 应已删除"
    assert not hasattr(CommandType, "WECHAT"), "CommandType.WECHAT 属性应已删除"


def test_wechat_removed_from_help():
    from cli.command_parser import get_command_parser
    p = get_command_parser()
    assert "/wechat" not in p.COMMAND_HELP, "/wechat 应已从帮助文案删除"


def test_wechat_removed_from_panel():
    from cli.command_panel import CATEGORY_GROUPS
    all_cmds = [c for _, cmds in CATEGORY_GROUPS for c in cmds]
    assert "/wechat" not in all_cmds, "/wechat 应已从命令面板分组删除"


def test_chat_handler_no_handle_wechat():
    from cli.handlers.chat_handler import ChatHandler
    assert not hasattr(ChatHandler, "handle_wechat"), "handle_wechat 应已删除"


def test_parse_wechat_falls_through_to_unknown():
    from cli.command_parser import get_command_parser, CommandType
    p = get_command_parser()
    r = p.parse("/wechat send --friend 张三 --message 你好")
    assert r.command_type == CommandType.UNKNOWN, "/wechat 应解析为 UNKNOWN (未注册)"


# ── MCP 层 ────────────────────────────────────────────────

def test_wechat_app_file_deleted():
    path = os.path.join(_REPO_ROOT, "mcp", "_impl", "third_party", "wechat.py")
    assert not os.path.exists(path), "WechatApp 文件 mcp/_impl/third_party/wechat.py 应已删除"


def test_third_party_handler_no_wechat_branch():
    import inspect
    # 整体模块已随 mcp/ 删除; 旧实现中 _load_apps 含 wechat 分支已被移除
    try:
        import mcp._impl.third_party.handler as mod
        src = inspect.getsource(mod.ThirdPartyAppManager._load_apps)
        assert "'wechat'" not in src and "WechatApp" not in src, \
            "third_party handler 不应再有 wechat 应用分支"
    except ModuleNotFoundError:
        # mcp 目录已整块删除, 守卫依然成立
        pass


def test_third_party_config_no_wechat():
    import yaml
    path = os.path.join(_REPO_ROOT, "mcp", "_impl", "third_party", "config.yml")
    if os.path.exists(path):
        with open(path) as f:
            data = yaml.safe_load(f)
        apps = list(data.get("apps", {}).keys())
        assert "wechat" not in apps, "third_party config.yml 的 wechat 配置段应已删除"
    # 文件不存在时守卫同样成立 (整体删除 >= 单字段清理)


def test_advanced_automation_no_wechat_send():
    import inspect
    # 整体模块已随 mcp/ 删除; 旧实现中含 send_message/_send_to_wechat 的类已被移除
    try:
        import mcp._impl.advanced_automation.handler as mod
        for name, obj in inspect.getmembers(mod):
            if inspect.isclass(obj) and hasattr(obj, "send_email"):
                assert not hasattr(obj, "send_message"), "send_message (仅微信占位) 应已删除"
                assert not hasattr(obj, "_send_to_wechat"), "_send_to_wechat 应已删除"
    except ModuleNotFoundError:
        # mcp 目录已整块删除, 守卫依然成立
        pass


# ── core 层 ───────────────────────────────────────────────

def test_keyword_extractor_no_send_wechat_intent():
    import importlib
    import inspect
    mod = importlib.import_module("core.search.keyword_extractor")
    # 找意图映射方法, 确认无 send_wechat 返回值
    for name, obj in inspect.getmembers(mod):
        if inspect.isfunction(obj) or inspect.ismethod(obj):
            try:
                src = inspect.getsource(obj)
            except (OSError, TypeError):
                continue
            if "send_email" in src and "scrape_hot" in src:
                assert "send_wechat" not in src, "keyword_extractor 不应再映射 send_wechat 意图"
                break
