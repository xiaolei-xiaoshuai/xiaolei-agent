"""回归守卫: M6 压测修复 (2026-09-23) — goals 快照箱 GC

prune_old_goals 两条淘汰规则 (防目录无界膨胀, 实测 17→20→23):
  1. 过期: mtime 超 30 天的烂尾快照淘汰 (只剩匹配地雷价值)
  2. 超额: 从新到旧保留 20 份, 其余淘汰
"""
import os
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents import goal_store


@pytest.fixture
def goals_dir(tmp_path, monkeypatch):
    d = tmp_path / "goals"
    d.mkdir()
    monkeypatch.setattr(goal_store, "GOALS_DIR", str(d))
    return d


def _mk(d, name, age_days):
    p = d / name
    p.write_text("{}", encoding="utf-8")
    t = time.time() - age_days * 86400
    os.utime(p, (t, t))
    return p


def test_expired_goals_pruned(goals_dir):
    _mk(goals_dir, "old1.json", 40)
    _mk(goals_dir, "old2.json", 40)
    _mk(goals_dir, "fresh.json", 1)
    removed = goal_store.prune_old_goals()
    assert removed == 2
    assert (goals_dir / "fresh.json").exists()
    assert not (goals_dir / "old1.json").exists()


def test_over_capacity_pruned_newest_kept(goals_dir):
    for i in range(25):
        _mk(goals_dir, f"g{i:02d}.json", age_days=0.1 * i)  # g00 最新
    removed = goal_store.prune_old_goals()
    assert removed == 5, f"超额应淘汰 5 份: {removed}"
    remaining = {p.name for p in goals_dir.glob("*.json")}
    assert "g00.json" in remaining and "g04.json" in remaining, "最新的应保留"
    assert "g24.json" not in remaining, "最旧的应淘汰"


def test_empty_dir_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(goal_store, "GOALS_DIR", str(tmp_path / "no_such_dir"))
    assert goal_store.prune_old_goals() == 0


def test_prune_is_idempotent_on_compliant_box(goals_dir):
    for i in range(5):
        _mk(goals_dir, f"ok{i}.json", age_days=1)
    assert goal_store.prune_old_goals() == 0
    assert goal_store.prune_old_goals() == 0
    assert len(list(goals_dir.glob("*.json"))) == 5
