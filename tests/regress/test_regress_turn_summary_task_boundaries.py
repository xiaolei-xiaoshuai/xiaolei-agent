"""回归守卫: 折叠器按任务边界分段 (2026-11-13 八数码/围棋/01题 现场)

事故: 会话 896351f8 同会话串了 01题(失败) → 八数码(成功) → 围棋(成功)。
旧 save_turn_summary 每次把整份 md 重写，折叠块里八数码的"已交付 ✅"和 01 的
"未能完成"被并成一段平铺 → 翻这个会话/数据库，八数码夹着失败摘要，看着像
"又失败了"；围棋是最后一个任务，files_written/exit_reason 全被它盖住，看着干净。

修法: save_turn_summary 按 task 去重累加 (json 里存 tasks 列表，每段自带
`## 任务: <前 40 字>` 边界 + 状态)，load_turn_summary 有 tasks 时按段重渲染
body，build_summary_fold_block 把每段边界头带进折叠块。同任务更新、异任务
新增段，不再覆盖。

红线: ① 同会话多任务 → 各段独立 (八数码段 ≠ 01题段，失败摘要不裹住成功段);
② 同任务重跑 → 该段更新而非新增 (不重复);
③ 旧数据 (无 tasks 键) → 回退 md body (不破既有守卫);
④ 折叠块里每段自带"任务/状态"，模型能分清"哪个任务什么状态"。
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
    return "foldtask123"


def _js(sid):
    return _rs.run_dir(sid) / "turn_summary" / "turn_summary.json"


def test_multi_task_segments_stay_separate(sid):
    """① 同会话多任务 → json 里各段独立，八数码段不被 01题失败摘要裹住。"""
    # 任务 1: 01题 (失败)
    ts.save_turn_summary(sid, task="小雷考题 01_sha-puzzle",
                        final_answer="很抱歉，本次任务未能完成",
                        exit_reason="verification_failed", completed=False)
    # 任务 2: 八数码 (成功)
    ts.save_turn_summary(sid, task="在桌面写一个八数码游戏",
                        final_answer="八数码游戏已交付 ✅",
                        exit_reason="completed_with_answer", completed=True)
    # 任务 3: 围棋 (成功)
    ts.save_turn_summary(sid, task="在桌面写一个围棋游戏",
                        final_answer="围棋游戏已交付 ✅",
                        exit_reason="completed_with_answer", completed=True)

    meta = json.loads(_js(sid).read_text())
    tasks = meta.get("tasks") or []
    assert len(tasks) == 3, f"三个异任务应有 3 段, 实际 {len(tasks)}: {tasks}"
    # 八数码段是"已完成"，不裹着 01 的失败
    bp = next(t for t in tasks if "八数码" in str(t.get("task", "")))
    assert bp.get("completed") is True
    assert "未能完成" not in str(bp.get("summary", "")), (
        "八数码段不得裹着 01 题的失败摘要")
    # 01 题段独立保留"未完成"
    t01 = next(t for t in tasks if "01_sha-puzzle" in str(t.get("task", "")))
    assert t01.get("completed") is False


def test_same_task_updates_not_duplicates(sid):
    """② 同任务重跑 → 该段更新而非新增 (防重复段)。"""
    ts.save_turn_summary(sid, task="在桌面写一个八数码游戏",
                        final_answer="第一版", exit_reason="in_progress",
                        completed=False)
    ts.save_turn_summary(sid, task="在桌面写一个八数码游戏",
                        final_answer="八数码已交付 ✅",
                        exit_reason="completed_with_answer", completed=True)
    tasks = json.loads(_js(sid).read_text()).get("tasks") or []
    assert len(tasks) == 1, f"同任务重跑应 1 段, 实际 {len(tasks)}"
    assert tasks[0].get("completed") is True
    assert "八数码已交付" in str(tasks[0].get("summary", ""))


def test_legacy_no_tasks_falls_back_to_md(sid):
    """③ 旧数据 (无 tasks 键) → 回退 md body, 不破既有守卫。"""
    # 手造一份无 tasks 的旧 json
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


def test_fold_block_has_task_boundaries(sid):
    """④ 折叠块里每段自带"任务/状态"边界，模型能分清哪个任务什么状态。"""
    ts.save_turn_summary(sid, task="小雷考题 01_sha-puzzle",
                        final_answer="未能完成", exit_reason="verification_failed",
                        completed=False)
    ts.save_turn_summary(sid, task="在桌面写一个八数码游戏",
                        final_answer="八数码游戏已交付 ✅",
                        exit_reason="completed_with_answer", completed=True)
    block = ts.build_summary_fold_block(
        sid, [{"role": "user", "content": "继续"}], "继续")
    assert block is not None
    # 两个任务边界头都在
    assert "## 任务:" in block, "折叠块须带任务边界头"
    assert "01_sha-puzzle" in block
    assert "八数码" in block
    # 八数码段状态是"已完成"，01 段状态是"在途/失败" —— 各自独立
    # 八数码"已交付"和 01"未能完成"不应混在同一段
    bp_pos = block.find("八数码游戏已交付")
    t01_pos = block.find("未能完成")
    assert bp_pos != -1 and t01_pos != -1
    # 八数码段 (已完成) 与 01 段 (在途) 之间应有"## 任务"边界头隔开
    assert block.count("## 任务:") >= 2


def test_load_rerenders_from_tasks(sid):
    """load_turn_summary 有 tasks 时按段重渲染 body (以 json 为准，非 md 快照)。"""
    ts.save_turn_summary(sid, task="在桌面写一个八数码游戏",
                        final_answer="八数码 v1", exit_reason="in_progress",
                        completed=False)
    ts.save_turn_summary(sid, task="在桌面写一个围棋游戏",
                        final_answer="围棋已交付", exit_reason="completed_with_answer",
                        completed=True)
    s = ts.load_turn_summary(sid)
    assert s is not None
    assert "## 任务:" in s["body"]
    assert "八数码 v1" in s["body"]
    assert "围棋已交付" in s["body"]
