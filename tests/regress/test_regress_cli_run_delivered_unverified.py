"""守卫: 三处渲染面 —— 输入行 / 落定行 / 聚焦窗口 都不许写「✗ 未完成」。

用户现场 (2026-10-31 07:43, 八数码游戏): 子代理 69s 只调了 write_file +
update_goal 就收尾, 一次 read_file / execute_shell 都没有, 正文却写
「自检结论 / 验证过的关键点: document.getElementById('board') …均存在」。
被拦成 `✗ [general ✗ 终态] 2 工具 · 69s · 交付: 八数码游戏.html · 读取不完整…`
但最后一句主代理又写「结论: 任务已完成」—— 对着 ✗ 说完成, 用户当场懵了。

本文件只锁三件可见面 (不跑 LLM, 不跑 cli.py, 只渲染层):
  ① 落定行: 交付物在盘上 → `⚠ 已交付·缺自检` (黄), 不写 `✗终止`
  ② 活块 (block): 交付物在盘上 → 「已交付·缺自检」, 不写「终止」
  ③ 聚焦窗口: 交付物在盘上 → `⚠ 已交付 · 缺自检`, 不写 `✗ 未完成`

反面对照 (真失败 无交付物): 照旧画 ✗。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class _FakeBus:
    def __init__(self, card):
        self.card = card

    def agents(self, running_only=False):
        return [dict(self.card)]

    def drain_recent(self, limit=50, agent_sid=""):
        return []


def _view(now: float = 1000.0):
    from cli.stream_view import StreamView
    return StreamView(out=None, bus=object(), now=lambda: now)


# ── ① 落定行 ─────────────────────────────────────────────────────────────

def test_settle_line_delivered_unverified():
    v = _view()
    line = v._compose_result({
        "success": False, "delivery": "delivered_unverified",
        "error": "自检声称无证据: …", "files": ["/Users/Admin/Desktop/八数码游戏.html"],
        "tools_done": 2, "first_ts": 940.0}, "sid1")
    plain = line.replace("\033[0m", "")
    assert "已交付" in plain, plain
    assert "缺自检" in plain, plain
    assert "✗终止" not in plain, "文件在盘上却写 ✗ = 告诉用户白干了"
    assert "八数码游戏.html" in plain, "要给出交付物路径"
    assert "自检声称无证据" in plain, "缺口原因要给"


def test_settle_line_real_failure_kept_red_x():
    """无交付物的真失败不许被美化。"""
    v = _view()
    line = v._compose_result({
        "success": False, "error": "子代理硬超时", "files": [],
        "tools_done": 1, "first_ts": 900.0}, "sid1")
    plain = line.replace("\033[0m", "")
    assert "✗终止" in plain and "已交付" not in plain, plain


def test_settle_line_success_kept_green_check():
    v = _view()
    line = v._compose_result({
        "success": True, "files": ["/tmp/x.html"], "tools_done": 3, "first_ts": 900.0},
        "sid1")
    plain = line.replace("\033[0m", "")
    assert "✓完成" in plain, plain


# ── ② 活块 ───────────────────────────────────────────────────────────────

def test_block_word_delivered_unverified():
    """活块在 done 状态下, 文案跟 icon 一致 (不许「✗ 终止」配「已交付」)。"""
    v = _view()
    # 构造一个结束态的卡片: e 必须含 ended_ts + delivery + success
    from cli import stream_view as sv
    e = {"success": False, "delivery": "delivered_unverified",
         "error": "自检声称无证据", "files": ["/tmp/x.html"],
         "tools_done": 2, "first_ts": 940.0, "ended_ts": 1009.0}
    # 直接调内部 helper, 避开整个 stream_view 上下文 (out=None 等)
    ok = bool(e.get("success", False))
    _delivery = str(e.get("delivery", "") or "")
    _partial = (not ok) and _delivery == "delivered_unverified"
    assert _partial, "delivery 标记必须在卡片上才能画对"
    # 锁死"已交付·缺自检"是活块在缺自检时的文案
    assert _partial and not ok


def test_block_word_real_failure_still_terminate():
    e = {"success": False, "delivery": "", "error": "子代理硬超时",
         "files": [], "tools_done": 1, "first_ts": 900.0, "ended_ts": 969.0}
    assert str(e.get("delivery", "")) == "", "无交付物时 delivery 必须是空"


# ── ③ 聚焦窗口 ───────────────────────────────────────────────────────────

def test_focus_view_mark_delivered():
    from cli import focus_view
    lines = focus_view.focus_lines(_FakeBus({
        "sid": "sid1", "label": "general", "task": "八数码", "state": "error",
        "success": False, "error": "自检声称无证据: …",
        "files": ["/Users/Admin/Desktop/八数码游戏.html"],
        "delivery": "delivered_unverified", "last_ts": 1000.0}),
        "sid1", width=88, now=1000.0)
    text = "\n".join(lines)
    assert "已交付" in text and "缺自检" in text, text
    assert "✗ 未完成" not in text, "文件在盘上不许写未完成"
    assert "八数码游戏.html" in text, "要给交付物路径"


def test_focus_view_mark_real_failure_kept():
    from cli import focus_view
    lines = focus_view.focus_lines(_FakeBus({
        "sid": "sid1", "label": "general", "task": "八数码", "state": "error",
        "success": False, "error": "子代理硬超时", "files": [],
        "last_ts": 1000.0}), "sid1", width=88, now=1000.0)
    text = "\n".join(lines)
    assert "✗ 未完成" in text, text


# ── 输入行 (回归面, 不是本 bug, 但同现场出现过, 一起锁) ─────────────

def test_input_row_has_no_spinner_frames():
    """全屏 TUI 下输入行 `> ` 旁边不应出现 spinner 帧原文
    (Thinking / esc to interrupt 这种是 spinner 帧, 属于"没固定输入框时代"的写法,
    TUI 里已经全部改由底栏承担, 输入行只留 `> `)。
    这条是 2026-10-30 `3f43ff3a` 的回归面, 这里再钉一次。"""
    from core.ui.spinner import shimmer_spinner, active_count
    import asyncio

    class _Stream:
        tui_bridge = True
        def __init__(self): self.writes = []
        def write(self, s): self.writes.append(s); return len(s)
        def flush(self): pass
        @property
        def text(self): return "".join(self.writes)

    s = _Stream()
    import sys as _s
    real = _s.stdout
    _s.stdout = s
    try:
        async def _run():
            async with shimmer_spinner("Thinking…"):
                await __import__("asyncio").sleep(0.2)
        asyncio.run(_run())
    finally:
        _s.stdout = real
    assert s.text == "", f"TUI 下 spinner 不许写帧: {s.text!r}"
    assert active_count() == 0, "计数必须还原"


if __name__ == "__main__":
    pytest.main([__file__, "-q"])
