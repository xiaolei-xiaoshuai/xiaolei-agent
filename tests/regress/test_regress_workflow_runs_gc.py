# tests/regress/test_regress_workflow_runs_gc.py
"""回归守卫: JS 编排快照 GC（2026-10-25, 遗留项②: workflow_runs/ 快照无界增长）。

根因/理由: cc-haha 只读画布数据源 `state_dir()/workflow_runs/`
（js_workflow.persist_workflow_run 每次 JS 编排运行落一份全量快照）只增不删——
长期使用无界增长。修法沿用步库 `_gc_ui_tool_steps` 先例同口径
（30 天 / 64 个; 步库热路径有 600s 节流, 快照是低频写路径直接调用无需节流）:

- gc_workflow_run_snapshots(now, max_files=64, max_age_days=30, bot="") —
  B1 2026-10-30: 按 bot 桶各算（不跨桶比较）; ① mtime 超 30 天先删（无论总数）
  ② 剩余按 mtime 升序淘汰到 64 个以内; 同时做存量平铺一次性迁移到小雷桶（幂等）。
- persist_workflow_run 写完快照后调用（内部静默 + 外层再包一层静默,
  GC 崩了绝不阻塞落盘/编排主流程）。

B1 2026-10-30 迁移: 快照从 workflow_runs/{ts}_{label}.json（平铺）→
workflow_runs/{bot_key}/{ts}_{label}.json（bot 工作区）；GC 改按 bot 桶，
测试路径断言同步更新（bot="" → 小雷桶）。

风格: _hermetic_environment 把 XIAOLEI_STATE_DIR 指到临时目录（生产
~/.xiaolei 不碰）; os.utime 伪造 mtime 免真等 30 天。
"""

import json
import os
import time

from core.multi_agent_v2.workflow import js_workflow
from core.multi_agent_v2.workflow.models import WorkflowResult


def _make_snapshots(state_dir, count: int, now: float, age_step_s: float = 1.0, bot: str = ""):
    """造 count 个 {ts}_{label}.json, mtime 从 now-age_step_s 到 now-count*age_step_s。

    B1 2026-10-30: bot="" → 落小雷桶（workflow_runs/小雷/）。
    """
    from core.multi_agent_v2.workflow.js_workflow import _safe_bot_key
    d = state_dir / "workflow_runs" / _safe_bot_key(bot)
    d.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        p = d / f"{1000 + i}_snap{i:03d}.json"
        p.write_text(json.dumps({"ts": 1000 + i, "agent_graph": {}, "bot": bot}), encoding="utf-8")
        mtime = now - (i + 1) * age_step_s
        os.utime(p, (mtime, mtime))
    return d


def test_gc_removes_stale_keeps_fresh(_hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    now = 1_000_000_000.0
    d = _make_snapshots(state_dir, 3, now, age_step_s=86400, bot="")  # B1: 小雷桶
    ancient = d / "0000_ancient.json"
    ancient.write_text(json.dumps({"ts": 0, "agent_graph": {}, "bot": ""}), encoding="utf-8")
    os.utime(ancient, (now - 40 * 86400, now - 40 * 86400))  # 40 天前 → 超 30 天线

    removed = js_workflow.gc_workflow_run_snapshots(now=now, bot="")  # B1: 小雷桶
    assert removed == 1, "只删 40 天前的 stale（3 天前的仍在线内）"
    assert not ancient.exists()
    assert len([p for p in d.iterdir() if p.name.endswith(".json")]) == 3


def test_gc_caps_file_count_to_max_files(_hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    now = 1_000_000_000.0
    d = _make_snapshots(state_dir, 70, now, bot="")  # B1: 小雷桶

    removed = js_workflow.gc_workflow_run_snapshots(now=now, max_files=64, bot="")  # B1: 小雷桶
    assert removed == 6, "70→64: 按 mtime 淘汰最旧 6 个"
    left = [p for p in d.iterdir() if p.name.endswith(".json")]
    assert len(left) == 64
    oldest_kept = min(p.stat().st_mtime for p in left)
    assert oldest_kept > now - 64.5, "留下的是最新的 64 个"


def test_gc_independent_buckets(_hermetic_environment):
    """B1 2026-10-30: 两个 bot 桶各自算容量线，不跨桶比较。"""
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    now = 1_000_000_000.0
    d_a = _make_snapshots(state_dir, 70, now, bot="botA")  # 超容量
    d_b = _make_snapshots(state_dir, 5, now, bot="botB")   # 不超

    removed_a = js_workflow.gc_workflow_run_snapshots(now=now, bot="botA")
    assert removed_a == 6, "botA 桶独立淘汰"
    assert len([p for p in d_a.iterdir() if p.name.endswith(".json")]) == 64

    removed_b = js_workflow.gc_workflow_run_snapshots(now=now, bot="botB")
    assert removed_b == 0, "botB 桶不超容量, 不删"
    assert len([p for p in d_b.iterdir() if p.name.endswith(".json")]) == 5


def test_gc_migrates_flat_snapshots(_hermetic_environment):
    """B1 2026-10-30: 存量平铺 workflow_runs/*.json 一次性迁进小雷桶（幂等）。"""
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    now = 1_000_000_000.0
    # 造平铺存量（旧格式, 直接落在 workflow_runs/ 顶层）
    flat_dir = state_dir / "workflow_runs"
    flat_dir.mkdir(parents=True, exist_ok=True)
    p = flat_dir / "0000_legacy.json"
    p.write_text(json.dumps({"ts": 0, "agent_graph": {}}), encoding="utf-8")

    js_workflow.gc_workflow_run_snapshots(now=now, bot="")  # 触发迁移
    assert not p.exists(), "平铺存量文件必须被迁走"
    xlb_dir = state_dir / "workflow_runs" / "小雷"
    assert (xlb_dir / "0000_legacy.json").exists(), "迁移后文件落在小雷桶"


def test_gc_migrate_is_idempotent(_hermetic_environment):
    """B1 2026-10-30: 平铺迁移幂等，第二次调用无平铺文件时静默返回。"""
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    now = 1_000_000_000.0
    js_workflow.gc_workflow_run_snapshots(now=now, bot="")  # 第一次（含迁移）
    r2 = js_workflow.gc_workflow_run_snapshots(now=now, bot="")  # 第二次（幂等）
    assert r2 == 0, "第二次调用无平铺文件, 删除数=0"


def test_gc_ignores_non_json_and_missing_dir(_hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    # ① 目录不存在 → 0, 不抛
    assert js_workflow.gc_workflow_run_snapshots(bot="") == 0
    # ② 目录内混入非 .json → 不动
    d = _make_snapshots(state_dir, 1, 1_000_000_000.0, bot="")
    junk = d / "README.txt"
    junk.write_text("x", encoding="utf-8")
    assert js_workflow.gc_workflow_run_snapshots(now=1_000_000_000.0, bot="") == 0
    assert junk.exists()


def test_persist_triggers_gc_once(monkeypatch, _hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)

    calls = []
    real_gc = js_workflow.gc_workflow_run_snapshots

    def spy_gc(**kw):
        calls.append(kw)
        return real_gc(**kw)

    monkeypatch.setattr(js_workflow, "gc_workflow_run_snapshots", spy_gc)
    p = js_workflow.persist_workflow_run(WorkflowResult(success=True, label="gc-test"))
    assert p is not None and len(calls) == 1, "落盘成功后必须触发一次 GC"
    assert (state_dir / "workflow_runs" / "小雷" / os.path.basename(p)).exists()


def test_persist_succeeds_even_if_gc_raises(monkeypatch, _hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)

    def boom(**kw):
        raise RuntimeError("GC 不应能弄死落盘主流程")

    monkeypatch.setattr(js_workflow, "gc_workflow_run_snapshots", boom)
    p = js_workflow.persist_workflow_run(WorkflowResult(success=True, label="gc-boom"))
    assert p is not None, "GC 抛异常不阻塞 persist"
    assert (state_dir / "workflow_runs" / "小雷" / os.path.basename(p)).exists()


def test_persist_path_keeps_directory_bounded(_hermetic_environment):
    """行为级: 70 份旧快照 + 1 次 persist → 小雷桶稳定在 64（含新快照）。"""
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    now = time.time()  # persist 内 GC 不带 now 参 → 走真时钟, 假 mtime 必须相对真 now 才只触发容量线
    d = _make_snapshots(state_dir, 70, now, bot="")  # B1: 小雷桶

    p = js_workflow.persist_workflow_run(WorkflowResult(success=True, label="cap-check"))
    assert p is not None
    left = [q for q in d.iterdir() if q.name.endswith(".json")]
    assert len(left) == 64, "persist 后小雷桶必须被容量线夹回 64（70 旧 + 1 新 → 淘汰 7 旧）"
    assert os.path.basename(p) in {q.name for q in left}, "新快照必须在留下的一批里"


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
