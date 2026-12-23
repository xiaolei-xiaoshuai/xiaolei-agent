"""回归守卫: 硬超时 partial 带上真实步数 steps_done（2026-10-30 实跑根因）。

现场（d661c4fa959b，百度热搜任务）:
  日志:   `Subagent [d661c4fa959b] 超时, 保留 partial rounds=0`
  ledger: `[子代理摘要] ... ❌ 子代理执行超时 (300s) | 工具 0 次 (0, 成功 0/0)`
  真相:   5 个 LLM 往返 / 6 次工具调用（fetch_url + execute_shell + write_file×3 + read_file）
  主代理侧 UI 也是按"轮次/步数"展示，两边口径打架。

根因（语义错配，不是"读错字段"）:
  `persist_subagent_checkpoint(rounds_done=ctx.react_depth)` 只在**轮末/轮初**写，
  而 `react_depth` 只在 ReAct 的**步骤循环结束后 +1**（`_MAX_STEPS_PER_ROUND=15`）。
  该子代理 6 步全耗在**第 0 轮的步骤循环内**就被 300s 掐死 → react_depth 永远是 0。
  `rounds_done` 的语义（已完成的大轮）本身没错（既有守卫
  `test_regress_subagent_hard_timeout_rounds_done.py` 锁死它），错的是**只报这一个数**，
  而人类和主代理真正关心的是"它到底干了几步"。

修法（不动 rounds_done 语义，新增并列字段）:
  1. `persist_subagent_checkpoint` 增加 `steps_done` 参数 → 写 `session.metadata["steps_done"]`。
  2. react_core 的轮末/步骤断点写点传 `steps_done=len(ctx.tool_results)`。
  3. 超时/异常/idle 的 `_fail_partial` 带上 `steps_done`（读 metadata, 缺失才 0）。
  4. ledger 摘要：工具计数不可用时写「不可用」而不是误导性的「工具 0 次」。

守卫 (TDD 先红后绿):
  1. checkpoint 写 steps_done。
  2. 硬超时 partial 带 steps_done=6（rounds_done 仍为 0，语义不变）。
  3. 既有 rounds_done 语义零回归。
  4. ledger 摘要不写「工具 0 次」当计数不可用。
"""
from __future__ import annotations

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
    mgr = _FakeSessionManager()
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: mgr)
    return mgr


def _run(coro):
    return asyncio.run(coro)


class TestStepsDoneCheckpoint:
    def test_checkpoint_writes_steps_done(self, hermetic):
        sess = hermetic.create()
        spawn_mod.persist_subagent_checkpoint(
            sess.session_id, rounds_done=0, steps_done=6)
        assert sess.metadata.get("steps_done") == 6, (
            f"checkpoint 应写 steps_done=6，实际: {sess.metadata.get('steps_done')}"
        )

    def test_steps_done_not_confused_with_rounds(self, hermetic):
        """rounds_done=0 与 steps_done=6 可以并存（本次实跑形状）。"""
        sess = hermetic.create()
        spawn_mod.persist_subagent_checkpoint(
            sess.session_id, rounds_done=0, steps_done=6)
        assert sess.metadata.get("rounds_done") == 0
        assert sess.metadata.get("steps_done") == 6


class TestHardTimeoutCarriesStepsDone:
    def test_timeout_partial_has_steps_done(self, hermetic):
        async def boom(**kw):
            raise asyncio.TimeoutError()

        _orig_create = hermetic.create

        def create_and_seed(**kwargs):
            s = _orig_create(**kwargs)
            # 模拟 run_react 内步骤断点已写: 6 步, 0 大轮
            s.metadata["rounds_done"] = 0
            s.metadata["steps_done"] = 6
            s.metadata["files_touched"] = ["/tmp/report.html"]
            return s

        hermetic.create = create_and_seed

        with patch.object(react_mod, "run_react", boom):
            out = _run(spawn_mod.spawn_subagent(
                "steps_done 探针任务", profile=AgentProfile.GENERAL, timeout=5))

        assert out["success"] is False
        assert out["partial"], f"硬超时必须带 partial: {out}"
        assert out["partial"]["steps_done"] == 6, (
            f"partial 应带真实步数 6，实际: {out['partial'].get('steps_done')}"
        )

    def test_rounds_done_semantics_unchanged(self, hermetic):
        """零回归：rounds_done 仍反映已完成大轮，不被 steps_done 覆盖。"""
        async def boom(**kw):
            raise asyncio.TimeoutError()

        _orig_create = hermetic.create

        def create_and_seed(**kwargs):
            s = _orig_create(**kwargs)
            s.metadata["rounds_done"] = 2
            s.metadata["steps_done"] = 6
            return s

        hermetic.create = create_and_seed

        with patch.object(react_mod, "run_react", boom):
            out = _run(spawn_mod.spawn_subagent(
                "rounds 语义探针", profile=AgentProfile.GENERAL, timeout=5))

        assert out["partial"]["rounds_done"] == 2, (
            f"rounds_done 语义被改坏了: {out['partial'].get('rounds_done')}"
        )
        assert out["partial"]["steps_done"] == 6


class TestLedgerDoesNotLie:
    def test_ledger_says_unavailable_not_zero(self, monkeypatch):
        """工具计数不可用（超时 result=None）→ 不写「工具 0 次」。"""
        captured = {}

        def _fake_append(user_id, session_id, role, content, **kw):
            captured["content"] = content

        import core.memory.conversation_ledger as _cl
        monkeypatch.setattr(_cl, "append_entry", _fake_append)

        sess = _FakeSession("sid_ledger")
        sess.state = "error"
        sess.error = "子代理执行超时 (300s)"
        sess.metadata["files_touched"] = ["/tmp/report.html"]

        spawn_mod._record_subagent_ledger_summary(
            user_id="u", session_id="s", session=sess,
            task_description="百度热搜任务", profile=AgentProfile.GENERAL,
            success=False, error="子代理执行超时 (300s)", output="",
            tool_results=[],   # 超时路径拿不到流水
        )
        content = captured.get("content", "")
        assert "工具 0 次" not in content, (
            f"ledger 不该在计数不可用时写「工具 0 次」: {content!r}"
        )
        assert "不可用" in content or "未采集" in content, (
            f"ledger 应明说计数不可用: {content!r}"
        )


class TestWiring:
    def test_react_core_passes_steps_done(self):
        import inspect

        src = inspect.getsource(react_mod)
        assert "steps_done=" in src, "react_core 的 checkpoint 调用没传 steps_done"

    def test_spawn_reads_steps_done_in_timeout_branch(self):
        import inspect

        src = inspect.getsource(spawn_mod.spawn_subagent)
        assert "steps_done" in src, "spawn_subagent 超时分支没透出 steps_done"
