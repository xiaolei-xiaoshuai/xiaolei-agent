"""P1 会话搜索匹配 bot 名回归守卫（2026-11-25）。

修 bug 必须同 commit 提交回归测试。
前端侧栏会话搜索（XlbShell.tsx）旧行为只匹配会话标题/ID/model，
用户按 bot 名（如"小雷"）搜不到会话。现把 s.bot 加入过滤字段。
"""
import inspect
import re
import pytest


def test_session_search_filters_by_bot_name():
    """XlbShell.tsx 会话搜索过滤必须包含 s.bot（按 bot 名命中）。"""
    src_path = "ui/omb/src/xlb/XlbShell.tsx"
    with open(src_path, encoding="utf-8") as f:
        src = f.read()
    # 找到 shownSessions 代码块
    idx = src.index("const shownSessions = sq")
    block = src[idx:idx + 200]
    # 必须包含 s.bot（旧行为只含 title/id/model）
    assert "s.bot" in block, f"会话搜索未加 bot 名匹配：{block}"
    # 必须保留现有字段（不倒退）
    assert "sessionTitle(s)" in block and "s.id" in block and "s.model" in block, \
        f"过滤字段倒退：{block}"
    # 不得出现旧版不含 bot 的纯写法
    old_block = block.replace("s.bot || \"\",", "")
    assert "[sessionTitle(s), s.id, s.model || \"default\"]" not in old_block, \
        "旧版不含 bot 的过滤写法仍在"
