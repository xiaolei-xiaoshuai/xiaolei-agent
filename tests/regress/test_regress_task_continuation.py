"""回归: 跨会话任务衔接 (goals 快照 → 续接上下文, 对齐 hermes -c/--continue)。

根因 (2026-09-20 审计): 被中间件强杀的未完成任务只留 goals/*.json 快照,
无任何续接通道 — 用户把 agent 最后一句 "I'll continue..." 粘回 CLI,
新会话跑偏 (实测粘回后分析错了项目)。Hermes 等价物: hermes -c / --resume latest。
"""
import json

import pytest

from core.memory import conversation_ledger as _cl_mod
from core.memory.task_continuation import build_continuation_context, find_last_unfinished


@pytest.fixture(autouse=True)
def _hermetic_ledger(tmp_path, monkeypatch):
    """C10 翻转后 list_unfinished ① 源读账本（HISTORY_ROOT）+ runs/（XIAOLEI_STATE_DIR）。

    旧测试只设 XIAOLEI_STATE_DIR，账本侧没 monkeypatch → 生产 ~/.xiaolei/history
    被 ① 源捞进清单 → 断言失败。
    """
    monkeypatch.setattr(_cl_mod, "HISTORY_ROOT", tmp_path / "history")


def _mk_goal(tmp, sid, **over):
    d = {"task": "T-%s" % sid, "exit_reason": "plan_completed", "rounds_done": 5,
         "max_rounds": 15, "progress_note": "n-%s" % sid, "files_written": [],
         "saved_at": "2026-09-20T10:0%s:00" % sid, "_task_id": sid}
    d.update(over)
    f = tmp / "goals" / ("%s.json" % sid)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def test_finds_latest_killed_goal(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    _mk_goal(tmp_path, "01")
    _mk_goal(tmp_path, "02", exit_reason="middleware_kill_plan")
    _mk_goal(tmp_path, "03", exit_reason="middleware_kill_llm")
    g = find_last_unfinished()
    assert g is not None and g["_task_id"] == "03", "应取 saved_at 最大的 kill 快照"


def test_completed_goals_not_resumable(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    _mk_goal(tmp_path, "01")
    assert find_last_unfinished() is None
    assert build_continuation_context() == ""


def test_continuation_block_has_durable_facts(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    _mk_goal(tmp_path, "02", exit_reason="middleware_kill_plan",
             progress_note="已写完 2/4 章节",
             files_written=["/tmp/百度热搜报告.html"])
    block = build_continuation_context()
    assert "T-02" in block
    assert "/tmp/百度热搜报告.html" in block
    assert "middleware_kill_plan" in block
    assert "任务接续" in block


def test_cli_wired_with_continue_flag():
    """回归锚: cli/cli.py 非交互模式必须支持 -c/--continue (对齐 hermes -c)。

    2026-10-22 迁移: CLI 不再直接调 build_continuation_context()（不传 hint =
    永远取全局最新断点, 新任务会被旧任务劫持），改走 resolve_cli_continuation
    (有 task 时只接同一件事的断点)。语义守卫见
    tests/regress/test_regress_new_task_not_hijacked_by_prior.py。
    """
    src = open("cli.py", encoding="utf-8").read()
    assert '"--continue", "-c"' in src
    assert "resolve_cli_continuation" in src
    assert "build_continuation_context()" not in src, (
        "CLI 不能再无 hint 地取全局最新断点"
    )
