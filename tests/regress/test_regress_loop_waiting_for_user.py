"""2026-11-29 外层循环「等待用户」交接回归守卫（现场 0d47ab51）。

根因：内层以「等用户操作/确认」交接收尾（澄清中间件 / 正文以「需要您的确认」
开头）时，外层循环把这次停等算成一轮 success=False；3 轮后 task_stuck 拉闸，
「agent 停下 → 用户操作 → 说继续 → agent 续跑」的周而复始断成「拉闸重开」。

修法（B 组）：
  - `_is_waiting_handoff(result)`：success=False 且（clarification_options 非空
    或 answer 以「需要您的确认」开头）→ 等待，不是失败；
  - `run_iteration`：等待任务不计卡死（计数清零）、轮末定标
    exit_reason=waiting_for_user（优先于 task_stuck 判定）、**done 保持 False**
    （暂停 ≠ 结束，-c / tick / /goal add 都能重新驱动）；
  - loop_handler 驱动层：见 waiting_for_user 打交接指引、停本轮驱动、
    横幅改「已暂停」（非「结束」）。
"""
import asyncio
import inspect

from core.multi_agent_v2.agents.loop_manager import (
    LoopManager,
    _is_waiting_handoff,
)


def _mgr(tasks, conditions=(), max_iter=10):
    m = LoopManager("u", "s")
    m.start_loop(list(tasks), list(conditions), max_iterations=max_iter)
    return m


def _ok():
    def fn(desc):
        return {"success": True, "answer": "done"}
    return fn


def _plain_fail():
    def fn(desc):
        return {"success": False, "answer": "boom"}
    return fn


def _waiting():
    def fn(desc):
        return {
            "success": False,
            "answer": "需要您的确认：\n\n请在网站完成注册后告诉我",
            "clarification_options": [
                {"label": "已完成，继续", "action": "accepted"},
                {"label": "取消任务", "action": "rejected"},
            ],
        }
    return fn


def _waiting_prefix_only():
    """编号行不足 2 条的澄清：clarification_options 未置位，只剩正文前缀。"""
    def fn(desc):
        return {"success": False, "answer": "需要您的确认：\n\n请输入邮箱验证码"}
    return fn


class TestIsWaitingHandoff:
    def test_structured_options_signal(self):
        assert _is_waiting_handoff(
            {"success": False, "clarification_options": [{"label": "a"}]}
        )

    def test_answer_prefix_signal(self):
        # options 缺位（负例场景）也要靠正文前缀认出来
        assert _is_waiting_handoff(
            {"success": False, "answer": "需要您的确认：\n\n请给我凭证"}
        )

    def test_success_never_waiting(self):
        assert not _is_waiting_handoff(
            {"success": True, "clarification_options": [{"label": "a"}]}
        )
        assert not _is_waiting_handoff({"success": True, "answer": "ok"})

    def test_plain_failure_not_waiting(self):
        assert not _is_waiting_handoff({"success": False, "answer": "boom"})
        assert not _is_waiting_handoff(None)
        assert not _is_waiting_handoff("not-a-dict")


class TestRunIterationWaiting:
    def test_waiting_soft_stop_not_failure(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "3")
        m = _mgr(["注册APIKey"])
        m._stuck[0] = 2  # 已有 2 连败，再来一轮普通失败就会拉 task_stuck
        out = asyncio.run(m.run_iteration(_waiting()))
        assert out["exit_reason"] == "waiting_for_user"
        assert out["waiting"] is True
        assert out["waiting_task"] == "注册APIKey"
        # 暂停 ≠ 结束：done 保持 False，循环可续驱动
        assert m.done is False
        assert m.tasks[0]["done"] is False
        assert m.tasks[0]["waiting"] is True
        # 等待不计卡死：计数清零（不是 2→3 拉闸）
        assert m._stuck[0] == 0

    def test_waiting_beats_stuck(self, monkeypatch):
        """人在环上时先停手等人：即便同轮另一任务已触发卡死阈值，
        也定标 waiting_for_user（卡死事实留待续驱动时重新累积）。"""
        monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "3")

        def fn(desc):
            if desc == "等用户":
                return {"success": False, "clarification_options": [{"label": "x"}]}
            return {"success": False, "answer": "boom"}

        m = _mgr(["等用户", "普通任务"])
        m._stuck = {0: 2, 1: 2}  # 两个任务都只差一轮就拉闸
        out = asyncio.run(m.run_iteration(fn))
        assert out["exit_reason"] == "waiting_for_user"
        assert m.done is False

    def test_plain_failures_still_task_stuck(self, monkeypatch):
        """旧行为守卫：无交接信号的普通失败 3 连仍拉 task_stuck。"""
        monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "3")
        m = _mgr(["taskA"])
        for _ in range(2):
            assert asyncio.run(m.run_iteration(_plain_fail()))["exit_reason"] is None
        out = asyncio.run(m.run_iteration(_plain_fail()))
        assert out["exit_reason"] == "task_stuck"
        assert m.done is True

    def test_waiting_resumable_after_user_action(self, monkeypatch):
        """周而复始：等待 → 用户完成操作 → 重新驱动同一任务即成功收尾。"""
        monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "3")
        m = _mgr(["注册APIKey"])
        out1 = asyncio.run(m.run_iteration(_waiting()))
        assert out1["exit_reason"] == "waiting_for_user" and not m.done
        # 用户操作完成（-c / tick / /goal add 重新驱动）
        out2 = asyncio.run(m.run_iteration(_ok()))
        assert out2["exit_reason"] == "all_done" and m.done is True

    def test_prefix_only_waiting(self, monkeypatch):
        """options 缺位的澄清（负例场景）同样认等待，不拉闸。"""
        monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "3")
        m = _mgr(["要凭证"])
        for _ in range(3):  # 旧行为下 3 连必拉闸
            out = asyncio.run(m.run_iteration(_waiting_prefix_only()))
            assert out["exit_reason"] == "waiting_for_user"
            assert m.done is False
        assert m._stuck[0] == 0  # 等待期计数不累积


class TestWaitingLedgerAndDriver:
    def test_persist_carries_waiting_snapshot(self, monkeypatch):
        """waiting_for_user 快照落账本：done=False + waiting 标记，
        供 list_pending_loops（认 done==False）纳入可续接集合。"""
        captured = {}

        def fake_append_entry(user_id, session_id, role, content, task="",
                              kind="", meta=None, **kw):
            captured["meta"] = meta

        monkeypatch.setattr(
            "core.multi_agent_v2.agents.loop_manager.append_entry",
            fake_append_entry,
        )
        m = _mgr(["要凭证"])
        asyncio.run(m.run_iteration(_waiting()))
        m.persist()
        assert captured["meta"]["exit_reason"] == "waiting_for_user"
        assert captured["meta"]["done"] is False
        assert captured["meta"]["tasks"][0]["waiting"] is True

    def test_restore_keeps_waiting_flag(self):
        m = LoopManager("u", "s")
        m.restore_from_state({
            "loop_id": "L1", "session_id": "s", "iteration": 1,
            "tasks": [{"desc": "要凭证", "done": False, "waiting": True}],
            "_stuck": {"0": 0},
        })
        assert m.tasks[0]["waiting"] is True

    def test_driver_prints_handoff_guidance(self):
        """驱动层源码守卫：waiting_for_user 有交接指引、横幅改「已暂停」。"""
        import cli.handlers.loop_handler as loop_handler
        src = inspect.getsource(loop_handler._run_loop_iterations)
        assert "waiting_for_user" in src
        assert "球在你这边" in src
        assert "已暂停" in src
