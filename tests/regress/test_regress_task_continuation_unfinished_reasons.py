"""回归: -c/继续上次 三处修复 (2026-09-21 通道补全)。

根因:
  1) REPL 只认 argv 的 -c; 会话内文本说"继续上次"会开全新会话跑偏;
  2) find_last_unfinished 只认 middleware_kill* — idle_round_limit/llm_timeout/
     round_limit 等未完成快照续不上;
  3) <任务接续> 块缺硬约束, 新会话仍从头重做（2026-09-20 实测跑偏后加的教训）。

修复位置:
  - core/memory/task_continuation.py: _is_unfinished_exit_reason /
    build_continuation_context 硬约束 / maybe_attach_continuation (文本层识别)
  - cli/handlers/chat_handler.py: handle_smart_request(+_with_history) 文本识别接线
  - cli/cli.py: argv -c 文案对齐 (不再只提 middleware_kill)
守卫目标 (tmp_path + XIAOLEI_STATE_DIR, hermetic):
  1) 任一未完成 exit_reason 可续接; 完成类/空 reason 不可
  2) 续接块含 "先 read_file / 只补抓缺失 / 不要从头重做" 硬约束
  3) maybe_attach_continuation: -c / --continue / 继续上次 三种写法; 幂等; 无快照剥标记
"""
import json

import pytest

from core.memory import conversation_ledger as _cl_mod
from core.memory.task_continuation import (
    _COMPLETED_EXIT_REASONS,
    build_continuation_context,
    find_last_unfinished,
    maybe_attach_continuation,
)


@pytest.fixture(autouse=True)
def _hermetic_ledger(tmp_path, monkeypatch):
    """C10 翻转后 list_unfinished ① 源读账本（HISTORY_ROOT）+ runs/（XIAOLEI_STATE_DIR）。

    旧测试只设 XIAOLEI_STATE_DIR，账本侧没 monkeypatch → 生产 ~/.xiaolei/history
    被 ① 源捞进清单（178 条未完成会话），`find_last_unfinished` 拿到的是生产数据
    而非 goals/ 文件 → 断言失败。这里把 HISTORY_ROOT 也锁到 tmp，保证 hermetic。
    """
    monkeypatch.setattr(_cl_mod, "HISTORY_ROOT", tmp_path / "history")


def _mk_goal(tmp, sid, exit_reason, saved_at=None, **over):
    d = {"task": f"T-{sid}", "exit_reason": exit_reason,
         "saved_at": saved_at or f"2026-09-21T10:0{int(sid[0])}:00",
         "progress_note": "已写完 2/4 章节", "files_written": [f"/tmp/out{sid}.html"],
         "rounds_done": 6, "max_rounds": 10, "_task_id": sid}
    d.update(over)
    f = tmp / "goals" / f"{sid}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return d


@pytest.mark.parametrize("reason", [
    "middleware_kill_plan", "middleware_kill_llm", "middleware_kill_tool",
    "idle_round_limit", "llm_timeout", "llm_error", "round_limit",
    "loop_detected", "no_progress_8_rounds", "missing_deliverable",
    "production_gate_no_deliverable", "data_reference_missing",
    "agent_declared_blocked", "user_aborted", "interrupted",
])
def test_any_unfinished_reason_resumable(tmp_path, monkeypatch, reason):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    _mk_goal(tmp_path, "01", reason)
    g = find_last_unfinished()
    assert g is not None and g["exit_reason"] == reason, f"{reason} 必须可续接"


@pytest.mark.parametrize("reason", ["", "plan_completed", "completed_with_answer",
                                    "deliverable_complete", "agent_declared_complete"])
def test_completed_or_empty_reason_not_resumable(tmp_path, monkeypatch, reason):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    _mk_goal(tmp_path, "01", reason)
    assert reason in _COMPLETED_EXIT_REASONS or reason == ""
    assert find_last_unfinished() is None


def test_latest_by_saved_at_still_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    _mk_goal(tmp_path, "01", "idle_round_limit", saved_at="2026-09-21T09:00:00")
    _mk_goal(tmp_path, "02", "llm_timeout", saved_at="2026-09-21T10:00:00")
    g = find_last_unfinished()
    assert g["_task_id"] == "02"


def test_continuation_block_hard_constraints(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    _mk_goal(tmp_path, "02", "idle_round_limit")
    blk = build_continuation_context()
    assert "任务接续" in blk
    assert "先 read_file" in blk, "硬约束: 先核对自己已产出文件"
    assert "只补抓/补齐缺失的部分" in blk, "硬约束: 缺什么补什么"
    assert "不要从头重做" in blk, "硬约束: 不从头重做"


@pytest.mark.parametrize("text", ["-c 把报告写完", "--continue 收尾",
                                  "继续上次: 完成 github 报告", "继续上次把剩余章节补完"])
def test_maybe_attach_recognizes_markers(tmp_path, monkeypatch, text):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    _mk_goal(tmp_path, "02", "llm_timeout")
    new_text, attached, marker = maybe_attach_continuation(text)
    assert marker and attached, f"{text!r} 必须识别出续接意图"
    assert "<任务接续>" in new_text
    # 幂等: 已挂块的文本不得二次挂
    t2, attached2, _ = maybe_attach_continuation(new_text)
    assert not attached2 and t2 == new_text


def test_maybe_attach_no_goal_strips_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    new_text, attached, marker = maybe_attach_continuation("-c 把报告写完")
    assert marker and not attached
    assert new_text == "把报告写完", "无快照时剥掉头部标记按新任务处理"
    # 普通文本无副作用
    t, a, m = maybe_attach_continuation("帮我分析这个项目")
    assert not m and not a and t == "帮我分析这个项目"


def test_repl_text_detection_wired_in_chat_handler():
    """回归锚: REPL 自然语言入口必须走 maybe_attach_continuation (不靠 argv)。

    2026-10-20 迁移: 两个入口的调用已带 `task_hint=`（续接断点跟着会话走, 不再
    永远取"全局最新"那条 —— 见 test_regress_continuation_scoped_to_session.py）。
    旧写法数的是字面量 `maybe_attach_continuation(request)`, 换行即失效; 改成数
    "带 task_hint 的调用点", 语义更强且不吃排版。
    2026-10-28 加固: 相对路径 open 会被前序测试 chdir 打穿 (本日 -k 过滤子集
    实翻车), 改仓库根绝对路径 — 守卫语义零变化。
    """
    from pathlib import Path
    _root = Path(__file__).resolve().parents[2]
    src = (_root / "cli" / "handlers" / "chat_handler.py").read_text(encoding="utf-8")
    assert "maybe_attach_continuation" in src
    n = src.count("maybe_attach_continuation(\n            request, task_hint=")
    assert n >= 2, f"两个自然语言入口都要接线 (且续接要跟着会话走), 实际 {n}"


def test_argv_continue_wiring_kept():
    """回归锚: cli/cli.py 非交互模式 argv -c/--continue 通道保持 (回归锚, 不删)。

    2026-10-22 迁移: 接线从 build_continuation_context() 改为
    resolve_cli_continuation(_extra_args) — 带 task 时只接同一件事的断点。
    语义守卫见 tests/regress/test_regress_new_task_not_hijacked_by_prior.py。
    """
    src = open("cli.py", encoding="utf-8").read()
    assert '"--continue", "-c"' in src
    assert "resolve_cli_continuation" in src
    assert "build_continuation_context()" not in src
