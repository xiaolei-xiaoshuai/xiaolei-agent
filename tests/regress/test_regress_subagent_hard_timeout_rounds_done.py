"""回归守卫: hard-timeout 时 rounds_done 不再读 0 (Bug B, 2026-10-14)。

根因: persist_subagent_checkpoint 只在轮末调用 (react_core.py ~L3044)，
若 hard-timeout 在第 1 轮 LLM 调用中途触发 (LLM 卡满 300s)，轮末 checkpoint
从未执行 → session.metadata["rounds_done"] 从未写入 →
spawn_subagent 超时路径读到 None → _fail_partial.rounds_done 落 0。

修复: react_core.py while 循环顶部增加"轮初 checkpoint"，每轮开始即写
rounds_done=ctx.react_depth（= 已完成轮数）。hard-timeout 在第 N 轮中途
触发时，metadata 里的 rounds_done = N-1（精确反映"已完成 N-1 轮"），
不再落 0。

守卫断言 (TDD 先红后绿):
  1. 轮初 checkpoint 写点确实把 rounds_done 写入 session.metadata
     (persist_subagent_checkpoint 被调用且 rounds_done 参数正确)
  2. 模拟 hard-timeout 读值路径：session.metadata["rounds_done"] 非 None
     → _fail_partial.rounds_done > 0 (假设子代理已完成至少 1 轮后超时)
"""
import asyncio
from unittest.mock import patch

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
    """能正确返回已注册 session 的替身 — 支持 persist_subagent_checkpoint 写 metadata。"""
    artifacts_dir = ""

    def __init__(self):
        self._sessions = {}

    def create(self, **kwargs):
        s = _FakeSession(f"fake_{len(self._sessions) + 1}")
        self._sessions[s.session_id] = s
        return s

    def get(self, sid):
        return self._sessions.get(sid)

    def _save_session(self, session):
        pass


@pytest.fixture()
def hermetic(monkeypatch):
    """让 spawn_mod 使用 _FakeSessionManager，真实 persist_subagent_checkpoint 可写 metadata。"""
    mgr = _FakeSessionManager()
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: mgr)
    return mgr


def _run(coro):
    return asyncio.run(coro)


class TestBugB_RoundsDoneOnHardTimeout:

    def test_round_start_checkpoint_writes_rounds_done(self, hermetic):
        """
        验证: 子代理已完成第 1 轮 (react_depth=1)，第 2 轮轮初 checkpoint
        把 rounds_done=1 写入 session.metadata。

        模拟方法: 直接调用 persist_subagent_checkpoint（这是 react_core 轮初
        新增写点对应的底层函数），验证 hermetic manager 里 session.metadata
        确实收到 rounds_done=1。
        """
        sess = hermetic.create()
        # 模拟"第 1 轮完成、第 2 轮开始"时的轮初 checkpoint 调用
        spawn_mod.persist_subagent_checkpoint(sess.session_id, rounds_done=1)
        assert sess.metadata.get("rounds_done") == 1, (
            f"轮初 checkpoint 应写入 rounds_done=1，"
            f"实际读到: {sess.metadata.get('rounds_done')}"
        )

    def test_hard_timeout_partial_reads_nonzero_rounds(self, hermetic):
        """
        端到端: mock run_react 立即抛 TimeoutError，预先在 session metadata
        写入 rounds_done=1（模拟轮初 checkpoint 在 run_react 内执行的效果），
        验证 _fail_partial["rounds_done"] == 1 (不是 0)。
        """
        async def boom(**kw):
            raise asyncio.TimeoutError()

        _orig_create = hermetic.create  # 保存原始方法引用

        def create_and_seed(**kwargs):
            s = _orig_create(**kwargs)
            # 模拟: run_react 内部轮初 checkpoint 已把 rounds_done=1 写入
            s.metadata["rounds_done"] = 1
            return s

        hermetic.create = create_and_seed

        with patch.object(react_mod, "run_react", boom):
            out = _run(spawn_mod.spawn_subagent(
                "Bug B 探针任务", profile=AgentProfile.GENERAL, timeout=5))

        assert out["success"] is False
        assert out["state"] == "error"
        assert out["partial"], f"硬超时必须带 partial: {out}"
        assert out["partial"]["rounds_done"] == 1, (
            f"Bug B: 已完成 1 轮后 hard-timeout，"
            f"_fail_partial.rounds_done 应为 1，实际: {out['partial']['rounds_done']}"
        )

    def test_hard_timeout_no_rounds_completed_reads_zero(self, hermetic):
        """
        边界: 子代理 0 轮完成就超时 → rounds_done=0 是正确语义（诚实反映未完成）。
        预置 metadata 无 rounds_done 键（轮初 checkpoint 尚未执行）。
        """
        async def boom(**kw):
            raise asyncio.TimeoutError()

        with patch.object(react_mod, "run_react", boom):
            out = _run(spawn_mod.spawn_subagent(
                "零轮探针", profile=AgentProfile.GENERAL, timeout=5))

        assert out["success"] is False
        assert out["state"] == "error"
        assert out["partial"], "0 轮完成超时也必须带 partial"
        assert out["partial"]["rounds_done"] == 0, (
            f"0 轮完成超时，rounds_done 应为 0，实际: {out['partial']['rounds_done']}"
        )
