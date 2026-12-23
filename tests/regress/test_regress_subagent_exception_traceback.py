# tests/regress/test_regress_subagent_exception_traceback.py
"""回归: 子代理异常 partial 带 traceback (钉死根因)。

根因: spawn.py 异常分支只存 str(e) (51e023dc33f1 的
"slice(None, 500, None)" KeyError 无 traceback, 无法定位具体哪一行)。
修复: spawn.py except 分支 _fail_partial 加 "traceback": traceback.format_exc()[:2000],
session.error 维持 str(e) 不变 (不破坏现有 error 文案契约)。

守卫目标 (hermetic: run_react 全 mock, 会话管理器内存替身, 无 LLM / 无网络):
  1) 异常 partial 含 traceback 键, 非空字符串
  2) traceback 文本含 "RuntimeError" (即真栈, 非空壳)
  3) session.error 仍是 str(e) (不破坏现有 error 契约)
  4) 硬超时路径 (asyncio.TimeoutError) 不受影响, partial 无 traceback 键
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

    def create(self, **kwargs):
        self._n += 1
        return _FakeSession(f"fake_{self._n}")

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


@pytest.fixture()
def hermetic(monkeypatch):
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())
    return monkeypatch


def _run(coro):
    return asyncio.run(coro)


def test_exception_partial_has_traceback(hermetic):
    """1+2) 异常 partial 含非空 traceback, 且真栈里有异常类名。"""
    async def boom(**kw):
        raise RuntimeError("probe exploded")

    hermetic.setattr(react_mod, "run_react", boom)
    out = _run(spawn_mod.spawn_subagent(
        "异常探针", profile=AgentProfile.GENERAL, timeout=5))

    assert out["success"] is False
    assert out["state"] == "error"
    partial = out["partial"]
    assert partial, f"异常必须带 partial: {out}"
    assert "traceback" in partial, f"partial 缺 traceback 键: {list(partial)}"
    assert isinstance(partial["traceback"], str) and partial["traceback"].strip()
    assert "RuntimeError" in partial["traceback"], partial["traceback"][:200]


def test_exception_error_keeps_str_e(hermetic):
    """3) session.error 仍是 str(e), 不破坏现有 error 文案契约。"""
    async def boom(**kw):
        raise RuntimeError("probe exploded")

    hermetic.setattr(react_mod, "run_react", boom)
    out = _run(spawn_mod.spawn_subagent(
        "异常探针", profile=AgentProfile.GENERAL, timeout=5))

    assert out["error"] == "子代理异常: probe exploded"
    assert "traceback" not in out["error"], "error 字段不应混入 traceback"


def test_hard_timeout_partial_has_no_traceback(hermetic):
    """4) 硬超时路径不受影响, partial 无 traceback 键 (超时不是 Exception)。"""
    async def boom(**kw):
        raise asyncio.TimeoutError()

    hermetic.setattr(react_mod, "run_react", boom)
    out = _run(spawn_mod.spawn_subagent(
        "硬超时探针", profile=AgentProfile.GENERAL, timeout=5))

    assert out["state"] == "error"
    assert out["partial"], f"硬超时必须带 partial: {out}"
    assert "traceback" not in out["partial"], "超时 partial 不应带 traceback"
