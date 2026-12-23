# tests/regress/test_regress_subagent_success_fallback_partial.py
"""回归: success-fallback error 分支 (判失败但 files_touched 非空) 也落 partial。

根因 (0e955c16d1ae, 真实 CLI 复现): 子代理"读了 2 个文件却没报错却被判失败"
(读 3 文件任务只读了 2 个被 read-missing 守卫驳回), 走 spawn.py 裸 else 分支
(error="" → "子代理未返回有效结果"), 旧不写 partial → 但 M6 轮末已把
files_touched 落进 metadata, 主代理却拿不到断点。

修复: spawn.py 裸 else 分支在 files_touched 非空时落 _fail_partial
(files_touched 为空 = 真没干活, 保持旧行为零回归)。

守卫目标 (hermetic: run_react mock 返回 success=False + error="", 会话管理器内存替身):
  1) success=False + error="" + files_touched 非空 → partial 非空且 files_read 含已读文件
  2) success=False + error="" + files_touched 空 (真没干活) → 不写 partial (旧行为)
"""
import asyncio
import os
import tempfile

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
    mgr = _FakeSessionManager()
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: mgr)
    return monkeypatch, mgr


def _run(coro):
    return asyncio.run(coro)


def test_success_fallback_with_files_touched_writes_partial(hermetic, monkeypatch):
    """1) 同 1b, 用 _PresetMgr 预置 files_touched → partial 必带 files_read。"""
    m, _ = hermetic
    async def fail_no_error(**kw):
        return {"success": False, "answer": "", "error": "",
                "exit_reason": "round_limit", "iterations": 2}
    m.setattr(react_mod, "run_react", fail_no_error)
    pmgr = _PresetMgr(None)
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: pmgr)

    out = _run(spawn_mod.spawn_subagent("读文件", profile=AgentProfile.GENERAL, timeout=5))
    assert out["success"] is False
    assert out["state"] == "error"
    assert out.get("partial"), f"files_touched 非空时必落 partial: {out}"
    assert out["partial"].get("files_read") == ["/x/a.py", "/x/b.py"], out["partial"]


class _PresetMgr:
    """预置 files_touched 的 session manager (模拟 M6 轮末已落 checkpoint)。"""
    def __init__(self, base):
        self._n = 0
        self.artifacts_dir = ""

    def create(self, **kwargs):
        self._n += 1
        s = _FakeSession(f"preset_{self._n}")
        s.metadata["files_touched"] = ["/x/a.py", "/x/b.py"]
        return s

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


def test_success_fallback_empty_files_touched_no_partial(hermetic, monkeypatch):
    """2) files_touched 空 (真没干活) → 不写 partial (保持旧行为零回归)。"""
    m, _ = hermetic
    async def fail_no_error(**kw):
        return {"success": False, "answer": "", "error": "",
                "exit_reason": "round_limit", "iterations": 0}
    m.setattr(react_mod, "run_react", fail_no_error)

    class _EmptyMgr(_PresetMgr):
        def create(self, **kwargs):
            self._n += 1
            return _FakeSession(f"empty_{self._n}")  # 不预置 files_touched

    emgr = _EmptyMgr(None)
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: emgr)

    out = _run(spawn_mod.spawn_subagent("读文件", profile=AgentProfile.GENERAL, timeout=5))
    assert out["success"] is False
    assert out.get("partial") is None, f"files_touched 空时不应写 partial: {out.get('partial')}"
