"""回归守卫：/goal · /loop 必须登记进 ⌘K 命令面板分组（CATEGORY_GROUPS）。

2026-11-25 现场：⌘K 搜 "goal"/"loop" → 「没有匹配的命令」。根因 = cli/command_panel.py
的 CATEGORY_GROUPS（命令面板唯一权威源，/help 也按它分组列命令）只有 9 组、不含
"/goal" "/loop"——两条命令 11-22 已在 CommandParser.COMMAND_MAP/COMMAND_HELP 能用，
但漏进面板分组 → ⌘K 面板（网页 ⌘K + CLI /help）搜不到。补登「🎯 外层循环」组后，
钉死它：goal/loop 必须在分组里、且两命令都带非空 desc。
"""


def test_goal_loop_in_category_groups():
    from cli.command_panel import CATEGORY_GROUPS

    all_cmds = [c for _, cmds in CATEGORY_GROUPS for c in cmds]
    assert "/goal" in all_cmds, "/goal 必须登记进命令面板分组（⌘K 可搜）"
    assert "/loop" in all_cmds, "/loop 必须登记进命令面板分组（⌘K 可搜）"


def test_goal_loop_share_outer_loop_group():
    """两者同组「外层循环」，避免下次改组时一个被丢。"""
    from cli.command_panel import CATEGORY_GROUPS

    holder = {title for title, cmds in CATEGORY_GROUPS if "/goal" in cmds}
    assert holder, "找不到 /goal 所在分组"
    for title in holder:
        group_cmds = next(cmds for t, cmds in CATEGORY_GROUPS if t == title)
        assert "/loop" in group_cmds, f"/loop 应与 /goal 同在「{title}」组"


def test_goal_loop_have_command_help_desc():
    """面板 desc 来自 CommandParser.COMMAND_HELP；缺 desc 会让 ⌘K 只显示命令名。"""
    from cli.command_parser import CommandParser

    help_map = CommandParser.COMMAND_HELP
    assert help_map.get("/goal"), "/goal 必须带 COMMAND_HELP desc（⌘K 面板显示说明）"
    assert help_map.get("/loop"), "/loop 必须带 COMMAND_HELP desc（⌘K 面板显示说明）"


def test_get_category_groups_surfaces_goal_loop():
    """走运行时 API（get_category_groups），不只看常量——动态 Plugins 组拼接路径也要含。"""
    from cli.command_panel import get_category_groups

    flat = [c for _, cmds in get_category_groups() for c in cmds]
    assert "/goal" in flat and "/loop" in flat, "get_category_groups() 必须能查到 /goal /loop"
