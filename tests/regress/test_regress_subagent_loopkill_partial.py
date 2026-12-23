# tests/regress/test_regress_subagent_loopkill_partial.py
"""回归: 循环检测硬杀 (middleware_kill_*) 子代理 partial 断点 (根治断点缺口)。

根因 (a959612b3316 / 4a2ce4118115, 真实 CLI 复现):
  同文件循环守卫 (middlewares Layer 6a) 硬杀是 run_react 正常返回 (exit_reason=
  middleware_kill_plan, 非抛异常), 旧 spawn.py 只有 idle/stall 两个 exit_reason
  分支写 partial → middleware_kill_* 走不进任何 partial 分支 → 主代理拿不到
  已读文件清单/轮次断点, 只能从头重做。
修复: spawn.py 新增 result.exit_reason.startswith("middleware_kill") 分支,
  组装 _fail_partial (rounds_done/error/files_read/exit_reason), 与 idle/stall
  同契约; state=error + success=False (循环检测是失败类, 不伪装完成)。

守卫目标 (hermetic: run_react mock 返回 middleware_kill_plan, 会话管理器内存替身):
  1) exit_reason=middleware_kill_plan → state=error + success=False + partial 非空
  2) partial 含 files_read 键 (来自 files_touched, 此处 mock 无 checkpoint → [])
  3) partial 含 exit_reason=middleware_kill_plan (可区分死因)
  4) 成功路径 (plan_completed) 不受影响: 无 partial, success=True
"""
import asyncio

import pytest

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.types import AgentProfile


class _FakeSession:
    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = "exploring"
        self.result = ""
        self.error = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}


class _FakeSessionManager:
    artifacts_dir = ""

    def __init__(self):
        self._n = 0
        self._last = None

    def create(self, **kwargs):
        self._n += 1
        s = _FakeSession(f"fake_{self._n}")
        self._last = s
        return s

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


@pytest.fixture()
def hermetic(monkeypatch):
    mgr = _FakeSessionManager()
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: mgr)
    return monkeypatch, mgr


def _run(coro):
    return asyncio.run(coro)


def test_loop_kill_returns_error_with_partial(hermetic):
    """1+2) middleware_kill_plan → state=error + success=False + 非空 partial (含 files_read)。"""
    m, mgr = hermetic

    async def ok_with_loop_kill(**kw):
        return {
            "success": False,
            "answer": "",
            "error": "循环检测：README.md 已被读取 5 次无写入，强制停止",
            "exit_reason": "middleware_kill_plan",
            "iterations": 1,
        }

    m.setattr(react_mod, "run_react", ok_with_loop_kill)
    out = _run(spawn_mod.spawn_subagent(
        "读文件汇报", profile=AgentProfile.GENERAL, timeout=5))

    assert out["success"] is False, f"循环检测杀应判失败: {out}"
    assert out["state"] == "error", f"循环检测杀应 state=error: {out}"
    partial = out.get("partial")
    assert partial, f"循环检测杀必须带 partial 断点: {out}"
    assert "files_read" in partial, f"partial 必须含 files_read 键: {list(partial)}"
    assert partial["files_read"] == [], "mock 无 files_touched checkpoint → 落 []"


def test_loop_kill_partial_carries_exit_reason(hermetic):
    """3) partial 带 exit_reason, 主代理可区分死因。"""
    m, mgr = hermetic

    async def ok_with_loop_kill(**kw):
        return {
            "success": False,
            "answer": "",
            "error": "循环检测：x",
            "exit_reason": "middleware_kill_plan",
            "iterations": 2,
        }

    m.setattr(react_mod, "run_react", ok_with_loop_kill)
    out = _run(spawn_mod.spawn_subagent(
        "读文件汇报", profile=AgentProfile.GENERAL, timeout=5))

    partial = out.get("partial")
    assert partial
    assert partial.get("exit_reason") == "middleware_kill_plan", partial
    assert partial.get("rounds_done") == 2, f"rounds_done 应取 iterations: {partial}"


def test_success_path_unaffected(hermetic):
    """4) plan_completed 成功路径不受影响: 无 partial, success=True。"""
    m, mgr = hermetic

    async def ok_completed(**kw):
        return {
            "success": True,
            "answer": "完成",
            "error": "",
            "exit_reason": "plan_completed",
            "iterations": 3,
        }

    m.setattr(react_mod, "run_react", ok_completed)
    out = _run(spawn_mod.spawn_subagent(
        "完成任务", profile=AgentProfile.GENERAL, timeout=5))

    assert out["success"] is True
    assert out["state"] == "completed"
    assert out.get("partial") is None, f"成功路径不应带 partial: {out.get('partial')}"
