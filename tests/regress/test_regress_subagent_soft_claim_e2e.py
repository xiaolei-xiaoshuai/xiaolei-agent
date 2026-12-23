"""端到端守卫 — 子代理软自称("自检结论")无回读证据不许判 error (2026-10-31)。

真实现场 `46f8e95f6ee8.json`（`xl_readgate_verify` 倒计时 HTML，2026-10-31 07:54）：子代理把文件
写到了盘上，但收尾正文写「自检结论…确认文件存在且包含 DOCTYPE、script 等」，账本里一次 read_file
回读都没有 → 声称门把它硬判成 `state=error`。本文件跑**真实 `spawn_subagent` 收尾链路**
（run_react 即 LLM 被打桩），复刻该现场，断言终态为 completed + delivered_unverified，而非 error。

全 hermetic：会话管理器内存替身、run_react / _llm_extract_expected_files / 落库落盘全 mock，
不碰生产 ~/.xiaolei 写路径、不调真 LLM、不写磁盘。
"""
import asyncio

import pytest

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.memory import session_db_standard as _sds
from core.multi_agent_v2.agents.subagent.events import EventKind, get_event_bus
from core.multi_agent_v2.agents.subagent.types import AgentProfile, SubagentSession


def _run(coro):
    return asyncio.run(coro)


class _RecordingSessionManager:
    """内存会话管理器（不落盘），可回查子代理最终 state / metadata。"""

    def __init__(self):
        self.sessions = {}

    def create(self, parent_id="", profile=AgentProfile.GENERAL, task="", **meta):
        s = SubagentSession.create(parent_id, profile, task, **meta)
        self.sessions[s.session_id] = s
        return s

    def get(self, sid):
        return self.sessions.get(sid)

    def _save_session(self, session):
        # 内存替身：不写磁盘
        pass


# 复刻 46f8e95f6ee8 的收尾正文（软自称，无"测试通过"硬声称）
_SOFT_ANSWER = (
    "任务完成。\n\n"
    "**自检结论**：文件写全且完整——`<!DOCTYPE html>` 声明、内联 CSS、JS 倒计时逻辑均在；"
    "已确认文件存在且包含 DOCTYPE、script 等。\n\n"
    "**最终文件**：`/tmp/xl_readgate_verify.html`"
)

# 软自称 + 硬声称并存（应判硬、驳回）
_HARD_ANSWER = _SOFT_ANSWER + "\n\n所有测试全部通过，验证器返回 0 失败。"


def _fake_run_react(answer):
    async def _impl(**kw):
        # 只调过 write_file，从没 read_file 回读 —— 与 46f8e95f6ee8 账本一致
        return {
            "success": True,
            # spawn 收尾读 result["answer"] 作为 output (见 spawn.py:1666)
            "answer": answer,
            "output": answer,
            "error": "",
            "exit_reason": "subagent_deliverable_complete",
            "iterations": 2,
            "tool_results": [
                {"success": True,
                 "tool_call": {"name": "write_file",
                               "arguments": {"path": "/tmp/xl_readgate_verify.html"}}},
            ],
        }
    return _impl


@pytest.fixture()
def hermetic(monkeypatch):
    # get_session_manager 必须返回同一个实例（否则 spawn 落库的会话在测试里查不到）
    _holder = {}

    def _get_mgr():
        if "mgr" not in _holder:
            _holder["mgr"] = _RecordingSessionManager()
        return _holder["mgr"]

    monkeypatch.setattr(spawn_mod, "get_session_manager", _get_mgr)
    # 子代理路径落库 / 落盘全 mock，不写生产目录
    monkeypatch.setattr(_sds, "safe_record_message", lambda *a, **k: True)
    # 长任务描述会触发 LLM 期望文件/读清单提取 —— 打桩，避免真 LLM
    async def _fake_llm_extract(*a, **k):
        return ([], None)
    monkeypatch.setattr(spawn_mod, "_llm_extract_expected_files", _fake_llm_extract)
    # 正则期望提取也打桩为空，确保不会因"期望文件缺失"触发磁盘物化、
    # 也不会因"期望读清单缺失"触发读取完整性门 —— 本文件只测软/硬声称门
    monkeypatch.setattr(spawn_mod, "_extract_expected_files", lambda *a, **k: set())
    monkeypatch.setattr(spawn_mod, "_extract_expected_reads", lambda *a, **k: set())
    return monkeypatch


def test_soft_claim_end_to_end_completes_not_error(hermetic):
    bus = get_event_bus()
    bus.reset()
    hermetic.setattr(react_mod, "run_react", _fake_run_react(_SOFT_ANSWER))

    out = _run(spawn_mod.spawn_subagent(
        "生成 /tmp/xl_readgate_verify.html 倒计时页面并自检",
        profile=AgentProfile.GENERAL, timeout=5))

    # 终态：成功 + completed + delivered_unverified（不驳回）
    assert out["success"] is True, out
    assert out["state"] == "completed", out

    sess = spawn_mod.get_session_manager().get(out["session_id"])
    assert sess is not None
    assert sess.metadata.get("delivery_state") == "delivered_unverified", sess.metadata
    assert sess.metadata.get("delivery_note") and "自检声称无证据" in sess.metadata["delivery_note"]

    # RESULT 事件透传 delivery（渲染层据此画"已交付·缺自检"）
    events = bus.drain_recent(100)
    result_ev = next(e for e in events if e.kind == EventKind.RESULT)
    assert result_ev.data["success"] is True
    assert result_ev.data["state"] == "completed"
    assert result_ev.data["delivery"] == "delivered_unverified"
    bus.reset()


def test_hard_claim_end_to_end_still_errors(hermetic):
    bus = get_event_bus()
    bus.reset()
    hermetic.setattr(react_mod, "run_react", _fake_run_react(_HARD_ANSWER))

    out = _run(spawn_mod.spawn_subagent(
        "生成 /tmp/xl_readgate_verify.html 倒计时页面并自检",
        profile=AgentProfile.GENERAL, timeout=5))

    # 硬声称("测试全部通过")无证据 = 真谎报 → 驳回
    assert out["success"] is False, out
    assert out["state"] == "error", out

    sess = spawn_mod.get_session_manager().get(out["session_id"])
    assert sess.metadata.get("delivery_state") == "delivered_unverified", sess.metadata

    events = bus.drain_recent(100)
    result_ev = next(e for e in events if e.kind == EventKind.RESULT)
    assert result_ev.data["success"] is False
    assert result_ev.data["state"] == "error"
    assert result_ev.data["delivery"] == "delivered_unverified"
    bus.reset()
