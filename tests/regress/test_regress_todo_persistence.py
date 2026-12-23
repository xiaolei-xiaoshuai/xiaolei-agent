"""回归守卫: todo 状态跨会话持久化 (2026-11-15)

场景: 代理执行中维护的 ctx.active_todos（content/status 列表）应随 turn_summary
落盘写入该任务段的 todos 字段；续接时 load_turn_summary 能把 todo 状态读回，
供 TUI 显示和 agent 续写参考。

红线:
① save_turn_summary 保存时，每个任务段必须携带 todos 字段；
② load_turn_summary 续接时，各任务段的 todos 状态能原样恢复；
③ 旧数据（无 tasks 键）回退 md body，不破既有守卫。
"""

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import turn_summary as ts
from core.memory import run_state as _rs


@pytest.fixture
def sid(tmp_path, monkeypatch):
    """把 run_state 的 runs_root 重定向到 tmp, hermetic (不碰生产 ~/.xiaolei)。"""
    _root = tmp_path / "runs"
    monkeypatch.setattr(_rs, "runs_root", lambda: _root)
    return "todotask123"


def _js(sid):
    return _rs.run_dir(sid) / "turn_summary" / "turn_summary.json"


_TODOS = [
    {"content": "写围棋棋盘", "status": "pending"},
    {"content": "实现落子规则", "status": "in_progress"},
    {"content": "添加胜负判断", "status": "pending"},
]


def test_save_writes_todos_field(sid):
    """turn_summary 保存时，每个任务段必须携带 todos 字段。"""
    ts.save_turn_summary(
        sid,
        task="在桌面写一个围棋游戏",
        final_answer="围棋进行中",
        exit_reason="in_progress",
        completed=False,
        todos=_TODOS,
    )
    meta = json.loads(_js(sid).read_text())
    tasks = meta.get("tasks") or []
    assert len(tasks) == 1, f"应有 1 段, 实际 {len(tasks)}: {tasks}"
    seg = tasks[0]
    assert "todos" in seg, "任务段必须携带 todos 字段"
    assert seg["todos"] == _TODOS, f"todos 应原样保存, 实际 {seg.get('todos')}"


def test_load_restores_todos(sid):
    """load_turn_summary 续接时，各任务段的 todos 状态能原样恢复。"""
    ts.save_turn_summary(
        sid,
        task="在桌面写一个围棋游戏",
        final_answer="围棋进行中",
        exit_reason="in_progress",
        completed=False,
        todos=_TODOS,
    )
    s = ts.load_turn_summary(sid)
    assert s is not None
    tasks = (s.get("meta") or {}).get("tasks") or []
    assert len(tasks) == 1
    assert tasks[0]["todos"] == _TODOS, f"续接应恢复 todos, 实际 {tasks[0].get('todos')}"


def test_legacy_no_tasks_falls_back_to_md(sid):
    """旧数据（无 tasks 键）回退 md body，不破既有守卫。"""
    sd = _rs.run_dir(sid) / "turn_summary"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "turn_summary.md").write_text(
        "# 本回合摘要（turn_summary）\n\n## 摘要\n旧数据摘要\n", encoding="utf-8")
    (sd / "turn_summary.json").write_text(
        json.dumps({"last_summary_index": 0, "task": "旧任务",
                    "exit_reason": "completed_with_answer", "completed": True},
                   ensure_ascii=False),
        encoding="utf-8")
    s = ts.load_turn_summary(sid)
    assert s is not None
    assert "旧数据摘要" in s["body"]
    assert "## 任务" not in s["body"], "旧数据无 tasks 键 → 不得注入分段头"
