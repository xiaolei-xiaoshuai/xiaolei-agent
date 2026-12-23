"""回归守卫: 子代理块的「完成秒数」与「完成/终止」文案 (2026-10-30 实跑根因)。

现场（用 18:00 那次百度热搜任务）:
  块面显示:
      ╭─ ✗ 任务：搜索百度热搜… · general ─── ctrl+f ⏎ 查看 ─╮
      │ 任务: 任务：搜索百度热搜并在桌面写一份分析报告…      │
      │ 完成 · 6 工具 · 1038s                                │
      ╰──────────────────────────────────────────────────────╯
  实际: 子代理 17:56:33 起跑, 18:01:33 硬超时 = **300s**, 且是 error 终止。
  第二块同理: 显示 417s, 实际 250s。

根因（`cli/stream_view.py::_block_rows` 的 done 分支）:
  1. `el = now - first_ts` —— 块是**活块**（`LiveRef` → `block_line()` 每次
     重绘都调 `_block_rows` 现算），done=True 后 `now` 继续走 → 秒数一直涨，
     直到整个主代理会话结束才 freeze（1038s = 到会话收尾时刻）。
     同一次失败的**落定行** `_compose_result` 打的是 300s（那时 now≈end），
     所以同一次失败在流里出现两个不同秒数。
  2. `live_plain` 硬编码 "完成 ·" —— 即使 icon 是 ✗（error）也写「完成」，
     标题和正文自相矛盾。

修法:
  1. `_register` 增加 `ended_ts`（None）。
  2. 终态置位处同时写 `e["ended_ts"] = self._now()`。
  3. `_block_rows` done 分支用 `ended_ts`（缺省才回退 now）算 el。
  4. `live_plain` 按 ok 区分「完成」/「终止」。

守卫 (TDD 先红后绿):
  1. done 块的秒数 = ended_ts - first_ts, 不随 now 增长。
  2. error 块的正文写「终止」, 不写「完成」。
  3. success 块仍写「完成」（零回归）。
  4. 未 done 的块仍是活秒数（进度可读, 零回归）。
  5. ended_ts 缺失时回退 now（老快照/测试替身不炸）。
"""
from __future__ import annotations

import io

import pytest


def _mk_view(now_val):
    """StreamView + 固定时钟; 注入 out/now 跳过 TTY 门控。"""
    from cli.stream_view import StreamView

    class _Clock:
        def __init__(self, v):
            self.t = v

        def __call__(self):
            return self.t

    clock = _Clock(now_val)
    sv = StreamView(out=io.StringIO(), now=clock)
    return sv, clock


class TestBlockElapsedFrozen:
    def test_done_block_elapsed_uses_ended_ts(self):
        """done 块秒数 = ended_ts - first_ts, now 前进不涨。"""
        sv, clock = _mk_view(1000.0)
        e = sv._register("sid1", "general", "任务：搜索百度热搜")
        e["first_ts"] = 700.0
        e["tools_done"] = 6
        e["done"] = True
        e["success"] = False
        e["ended_ts"] = 1000.0

        rows = sv._block_rows(e, "sid1")
        assert "300s" in rows[2], f"应为实际 300s: {rows[2]!r}"

        # 主代理会话又跑了 38s（真实现场: 到 18:13:51 才 freeze）
        clock.t = 1038.0
        rows2 = sv._block_rows(e, "sid1")
        assert "300s" in rows2[2], f"秒数不该随 now 上涨: {rows2[2]!r}"
        assert "1038s" not in rows2[2] and "338s" not in rows2[2]

    def test_error_block_says_terminated(self):
        """error 块正文写「终止」, 不写「完成」。"""
        sv, _ = _mk_view(1000.0)
        e = sv._register("sid2", "general", "任务X")
        e.update({"first_ts": 700.0, "tools_done": 6, "done": True,
                  "success": False, "ended_ts": 1000.0})
        rows = sv._block_rows(e, "sid2")
        assert "终止" in rows[2], f"error 块应写「终止」: {rows[2]!r}"
        assert "完成" not in rows[2], f"error 块不该写「完成」: {rows[2]!r}"

    def test_success_block_still_says_completed(self):
        """success 块零回归：仍写「完成」。"""
        sv, _ = _mk_view(1000.0)
        e = sv._register("sid3", "general", "任务Y")
        e.update({"first_ts": 900.0, "tools_done": 2, "done": True,
                  "success": True, "ended_ts": 1000.0})
        rows = sv._block_rows(e, "sid3")
        assert "完成" in rows[2], f"success 块应写「完成」: {rows[2]!r}"
        assert "100s" in rows[2], f"应为 100s: {rows[2]!r}"

    def test_running_block_still_live(self):
        """未 done 的块保持活秒数（进度可读）。"""
        sv, clock = _mk_view(1000.0)
        e = sv._register("sid4", "general", "任务Z")
        e["first_ts"] = 970.0
        e["max_rounds"] = 15
        e["rounds"] = 3
        rows = sv._block_rows(e, "sid4")
        assert "30s" in rows[2], f"活动线应显示 30s: {rows[2]!r}"
        clock.t = 1010.0
        rows2 = sv._block_rows(e, "sid4")
        assert "40s" in rows2[2], f"活动线应跟着涨到 40s: {rows2[2]!r}"

    def test_missing_ended_ts_falls_back_to_now(self):
        """ended_ts 缺失（老快照）→ 回退 now, 不炸。"""
        sv, _ = _mk_view(1000.0)
        e = sv._register("sid5", "general", "任务W")
        e.update({"first_ts": 900.0, "done": True, "success": True})
        rows = sv._block_rows(e, "sid5")
        assert "100s" in rows[2], f"缺 ended_ts 应回退 now-first_ts: {rows[2]!r}"


class TestEndedTsIsWritten:
    def test_result_event_sets_ended_ts(self):
        """终态事件处理里必须写 ended_ts（否则 done 块永远活算）。"""
        import inspect

        from cli import stream_view

        src = inspect.getsource(stream_view)
        assert '"ended_ts"' in src, "stream_view 没有 ended_ts 字段"
        # 登记处初始化 + 终态处赋值，至少两处
        assert src.count("ended_ts") >= 3, (
            f"ended_ts 只出现 {src.count('ended_ts')} 次 — 应含登记/赋值/读取三处"
        )
