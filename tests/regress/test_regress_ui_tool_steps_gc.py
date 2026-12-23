# tests/regress/test_regress_ui_tool_steps_gc.py
"""回归守卫: UI 轻引擎步库 GC（2026-10-25, 遗留小项③收口）。

根因/理由: session_adapter 在轻引擎 tool_result 时把完成步追加到
state_dir()/ui_tool_steps/{sid}.jsonl（SSE 兜底回放源, 见
test_regress_ui_tool_steps.py）。该目录只增不删——长期运行的 8001
进程每个新 UI 会话产生一个新 jsonl, 无界增长。实测当下 1 文件 4KB
无压力, 但缺一道确定性兜底。

修法（api/routes/session_adapter.py）:
- _gc_ui_tool_steps(now, max_files=64, max_age_days=30) —
  ① mtime 超 30 天先删（无论总数）② 剩余按 mtime 升序淘汰到 64 个以内;
- _append_tool_step 每次追加时按 600s 节流触发 GC（模块级 _last_ui_steps_gc,
  不做每步全目录扫描）; GC/append 全程静默失败——绝不阻塞事件流。

风格: _hermetic_environment 把 XIAOLEI_STATE_DIR 指到临时目录（生产
~/.xiaolei 不碰）; os.utime 伪造 mtime 免真等 30 天。
"""

import json
import os

from api.routes import session_adapter


def _make_step_files(state_dir, count: int, now: float, age_step_s: float = 60.0):
    """造 count 个 {sid}.jsonl, mtime 从 now-age_step_s 到 now-(count)*age_step_s（越靠后越新）。"""
    d = state_dir / "ui_tool_steps"
    d.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in range(count):
        p = d / f"sid_{i:03d}.jsonl"
        p.write_text(json.dumps({"tool": "read_file", "ok": True, "ts": 1.0}) + "\n",
                     encoding="utf-8")
        mtime = now - (i + 1) * age_step_s
        os.utime(p, (mtime, mtime))
        paths.append(p)
    return d, paths


def test_gc_removes_stale_files_keeps_fresh(_hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    now = 1_000_000_000.0
    d, paths = _make_step_files(state_dir, 3, now, age_step_s=86400)  # 每格 1 天: 1/2/3 天前
    stale = d / "ancient.jsonl"
    stale.write_text("{}\n", encoding="utf-8")
    os.utime(stale, (now - 40 * 86400, now - 40 * 86400))  # 40 天前 → 超 30 天线

    removed = session_adapter._gc_ui_tool_steps(now=now)
    assert removed == 1, "只删 40 天前的 stale 文件（3 天前的仍在线内）"
    assert not stale.exists()
    assert all(p.exists() for p in paths)


def test_gc_caps_file_count_to_max_files(_hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    now = 1_000_000_000.0
    d, paths = _make_step_files(state_dir, 70, now, age_step_s=1.0)  # 70 个新鲜文件

    removed = session_adapter._gc_ui_tool_steps(now=now, max_files=64)
    assert removed == 6, "70→64: 按 mtime 淘汰最旧 6 个"
    left = [p for p in d.iterdir() if p.name.endswith(".jsonl")]
    assert len(left) == 64
    oldest_kept = min(p.stat().st_mtime for p in left)
    assert oldest_kept > now - 64.5, "留下的是最新的 64 个"


def test_gc_ignores_non_jsonl_and_missing_dir(_hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    # ① 目录不存在 → 0, 不抛
    assert session_adapter._gc_ui_tool_steps() == 0
    # ② 目录内混入非 .jsonl → 不动
    d = state_dir / "ui_tool_steps"
    d.mkdir(parents=True, exist_ok=True)
    junk = d / "README.txt"
    junk.write_text("x", encoding="utf-8")
    assert session_adapter._gc_ui_tool_steps() == 0
    assert junk.exists()


def test_append_triggers_gc_only_once_within_window(monkeypatch, _hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    d, _ = _make_step_files(state_dir, 2, now=1_000_000_000.0)

    calls = []
    real_gc = session_adapter._gc_ui_tool_steps

    def spy_gc(now=None, **kw):
        calls.append(now)
        return real_gc(now=now, **kw)

    monkeypatch.setattr(session_adapter, "_gc_ui_tool_steps", spy_gc)
    monkeypatch.setattr(session_adapter, "_last_ui_steps_gc", 0.0)  # 冷启动 → 首次 append 必 GC

    session_adapter._append_tool_step("gc-a", {"tool": "t", "ok": True, "ts": 1.0})
    assert len(calls) == 1, "600s 窗口冷启动: 首次 append 触发 GC"
    first = session_adapter._last_ui_steps_gc

    session_adapter._append_tool_step("gc-b", {"tool": "t", "ok": True, "ts": 1.0})
    assert len(calls) == 1, "窗口内（<600s）第二次 append 不重复 GC"
    assert session_adapter._last_ui_steps_gc == first
    # 步本身照常落盘
    assert d / "gc-a.jsonl" in list(d.iterdir())


def test_append_succeeds_even_if_gc_raises(monkeypatch, _hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)

    def boom(now=None, **kw):
        raise RuntimeError("GC 不应能弄死事件流")

    monkeypatch.setattr(session_adapter, "_gc_ui_tool_steps", boom)
    monkeypatch.setattr(session_adapter, "_last_ui_steps_gc", 0.0)

    # append 必须静默吞掉 GC 异常, 步仍落盘
    session_adapter._append_tool_step("gc-c", {"tool": "write_file", "ok": True, "ts": 2.0})
    p = state_dir / "ui_tool_steps" / "gc-c.jsonl"
    assert p.exists(), "GC 抛异常不阻塞 append"
    row = json.loads(p.read_text(encoding="utf-8"))
    assert row["tool"] == "write_file"
