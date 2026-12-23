# tests/regress/test_regress_completion_gate_evidence_freshness.py
"""回归守卫: 完成门证据时效 — 三天前的旧产物不算本轮成果 (2026-11-01, 遗留 D)

现场 (网页会话 c4c9d8c6, 13:04):
    新任务「搜索百度热搜」没做任何事, 却报"目录文件清单.md（1975 字节，
    系统验证通过）"—— 该文件 mtime 是 2026-10-27 的旧产物, 是从
    `sessions/<sid>.json` 历史里抄来的旧事实。

根因:
    `_has_real_deliverable` 的磁盘兜底（第 3 条, 2026-10-31 为 Super Mario
    事故加的）只看"文件真实存在且非空", 不看**这轮有没有改过它**。
    账本路径(1)与委派核实路径(2)天然新鲜（本轮刚写/刚核实），唯一会引用
    旧文件的是磁盘兜底。

修法:
    `_turn_file_modified_after(ctx, path)`: 兜底路径额外要求
    `mtime >= _react_started_at - 2s`。本轮开始时间未知（直接调函数的
    测试桩）→ 放行不误杀；边界 ±2s 容错时钟回拨。

对照（不许修过头）:
    - 本轮**刚**写过的文件（mtime 新于本轮开始）→ 照旧算交付物;
    - 账本 file_written / 委派核实路径**不受**时效检查影响（它们是行为事实）。
"""
import os
import tempfile
from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _has_real_deliverable,
    _turn_file_modified_after,
)


def _plain_dir():
    """非临时根（/var/folders 下会被判 scratch）。"""
    return tempfile.mkdtemp(prefix="_gate_freshness_", dir=os.getcwd())


def _ctx(task_text: str, started_at: float = 0.0, anchor: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        task_progress=None,
        _verified_deliverable_paths=[],
        task_description=task_text,
        _goal_anchor=anchor,
        _react_started_at=started_at,
    )


def test_stale_required_file_is_not_a_deliverable():
    """旧文件（mtime 远早于本轮开始）+ 空账本 → 零交付（c4c9d8c6 场景）。"""
    d = _plain_dir()
    target = os.path.join(d, "ui.js")
    with open(target, "w", encoding="utf-8") as f:
        f.write("# 旧清单\n")
    # 把 mtime 拨到 3 天前
    import time as _t
    os.utime(target, (99_000_000_000, 99_000_000_000))

    ctx = _ctx(f"用 write_file 实现 UI，写入 {target}", started_at=_t.time())
    assert _turn_file_modified_after(ctx, target) is False
    assert _has_real_deliverable(ctx) is False, "三天前的旧产物被当成本轮交付物"


def test_fresh_file_still_counts_as_deliverable():
    """本轮刚写的文件（mtime 新于本轮开始）→ 照旧算交付物。"""
    d = _plain_dir()
    target = os.path.join(d, "ui.js")
    with open(target, "w", encoding="utf-8") as f:
        f.write("// ui\n")
    import time as _t
    ctx = _ctx(f"用 write_file 实现 UI，写入 {target}", started_at=_t.time() - 30)
    assert _turn_file_modified_after(ctx, target) is True
    assert _has_real_deliverable(ctx) is True


def test_unknown_start_time_is_permissive():
    """直接调函数的测试桩（无 _react_started_at）→ 放行, 不误杀既有兜底。"""
    d = _plain_dir()
    target = os.path.join(d, "ui.js")
    with open(target, "w", encoding="utf-8") as f:
        f.write("// ui\n")
    ctx = _ctx(f"用 write_file 实现 UI，写入 {target}", started_at=0.0)
    assert _turn_file_modified_after(ctx, target) is True
    assert _has_real_deliverable(ctx) is True


def test_boundary_within_two_seconds_passes():
    """±2s 容错: mtime 恰在本轮开始时刻 → 算新鲜（时钟回拨不误杀）。"""
    import time as _t
    d = _plain_dir()
    target = os.path.join(d, "a.md")
    with open(target, "w") as f:
        f.write("x")
    _now = _t.time()
    os.utime(target, (_now, _now))
    ctx = _ctx(f"写 {target}", started_at=_now + 1.0)  # mtime 比开始早 1s < 2s
    assert _turn_file_modified_after(ctx, target) is True


def test_older_than_two_seconds_fails():
    import time as _t
    d = _plain_dir()
    target = os.path.join(d, "a.md")
    with open(target, "w") as f:
        f.write("x")
    _now = _t.time()
    os.utime(target, (_now - 100, _now - 100))
    ctx = _ctx(f"写 {target}", started_at=_now)
    assert _turn_file_modified_after(ctx, target) is False


def test_delegated_path_is_not_subject_to_freshness():
    """委派核实路径（_verified_deliverable_paths）是**行为事实**，
    主代理回读过旧文件就是核实过 → 不受时效检查影响（只兜底路径收时效）。"""
    d = _plain_dir()
    target = os.path.join(d, "report.md")
    with open(target, "w") as f:
        f.write("ok")
    import time as _t
    os.utime(target, (99_000_000_000, 99_000_000_000))
    ctx = _ctx(f"派子代理写 {target} 并核实", started_at=_t.time())
    ctx._verified_deliverable_paths = [target]
    assert _has_real_deliverable(ctx) is True
