# tests/regress/test_regress_perm_hold_policy.py
"""回归守卫: PERM_TIMEOUT 应答策略可配 (deny / hold), 2026-11-09 Commit 4。

动机: 无应答 60s 自动拒绝把「用户暂时离开」和「拒绝」混同。对标 OpenCode
permission 的"死等"语义，但保留无人值守降级保护：

  action="deny" (默认, 线上行为不变) → 超时 60s 拒绝
  action="hold" + 有回调           → 每次只 wait_for(PERM_TIMEOUT)，到期记
                                      "人类等待"后继续等，直到用户应答
  action="hold" + 无回调           → 降级 deny（没人可等，绝不无限挂起）

防死锁: 全局 _ASK_LOCK 下，hold 模式的**排队数**达到
XIAOLEI_PERM_HOLD_QUEUE_MAX(默认 3) 时退回 deny，避免用户永不回来把进程卡死。

守卫目标:
  1) hold + 快回调 → ALLOW（不是 PERM_DENY）
  2) hold + 回调跨过多个 PERM_TIMEOUT 才应答 → 仍 ALLOW，且回调被重试多次
  3) deny（默认）→ 超时 PERM_DENY
  4) hold + 无回调（无人值守）→ 降级 PERM_DENY
  5) hold 期间「人类等待」持续记账（工具超时预算可剔除人等）
  6) permission_gate 排队满 → 不弹窗直接 deny；未满 → 正常询问
"""
from __future__ import annotations

import asyncio
import types

import pytest

import core.services.clarification_service as cs_module
from core.services.clarification_service import (
    PERM_DENY,
    ClarificationService,
)
import core.multi_agent_v2.tools.permission_gate as gate


# ── 1) hold: 跨多个超时周期仍等人 ───────────────────────────────

async def test_hold_keeps_waiting_until_callback_answers(monkeypatch):
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 0.05)
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT_ACTION", "hold")

    cs = ClarificationService()
    calls = {"n": 0}

    async def cb(q):
        calls["n"] += 1
        if calls["n"] < 3:
            await asyncio.sleep(10)   # 每轮都会被 wait_for 超时取消
        return "allow"

    cs.set_permission_ask_callback(cb, requires_tty=False)
    out = await asyncio.wait_for(
        cs.ask_permission(permission_type=None, description="hold 用例"),
        timeout=5,
    )
    assert out == "allow", f"hold 必须继续等人, 不能超时拒绝: {out!r}"
    assert calls["n"] >= 3, f"回调应被重试多次, 实际 {calls['n']} 次"


async def test_hold_fast_callback_still_allow(monkeypatch):
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 5.0)
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT_ACTION", "hold")

    cs = ClarificationService()

    async def cb(q):
        return "allow_session"

    cs.set_permission_ask_callback(cb, requires_tty=False)
    out = await cs.ask_permission(permission_type=None, description="hold 快回调")
    assert out == "allow_session"


# ── 2) deny: 默认行为不变 ───────────────────────────────────────

async def test_deny_policy_times_out_to_deny(monkeypatch):
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 0.05)
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT_ACTION", "deny")

    cs = ClarificationService()

    async def slow(q):
        await asyncio.sleep(1.0)
        return "allow"

    cs.set_permission_ask_callback(slow, requires_tty=False)
    out = await cs.ask_permission(permission_type=None, description="deny 用例")
    assert out == PERM_DENY


def test_default_action_is_deny():
    # 默认必须保持线上行为（不改变现有线上语义）
    assert cs_module.PERM_TIMEOUT == 60.0
    assert cs_module.PERM_TIMEOUT_ACTION in ("deny", "hold")
    # 模块默认值（未设 env 时）
    import os
    if not os.environ.get("XIAOLEI_PERM_TIMEOUT_ACTION"):
        assert cs_module.PERM_TIMEOUT_ACTION == "deny"


# ── 3) 无人值守降级 ─────────────────────────────────────────────

async def test_hold_without_callback_degrades_to_deny(monkeypatch):
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT_ACTION", "hold")
    cs = ClarificationService()   # 没有注册回调 = 无人值守
    out = await cs.ask_permission(permission_type=None, description="无人值守")
    assert out == PERM_DENY, "hold 但无回调必须降级拒绝, 不得永久挂起"


# ── 4) hold 期间人类等待记账 (工具超时预算可剔除) ────────────────

async def test_hold_notes_human_wait(monkeypatch):
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 0.05)
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT_ACTION", "hold")

    cs = ClarificationService()
    calls = {"n": 0}

    async def cb(q):
        calls["n"] += 1
        if calls["n"] < 2:
            await asyncio.sleep(10)
        return "allow"

    cs.set_permission_ask_callback(cb, requires_tty=False)
    scope = "regress-hold-scope"
    before = gate.human_wait_total(scope)
    out = await cs.ask_permission(
        permission_type=None, description="hold 记账", human_wait_scope=scope,
    )
    assert out == "allow"
    after = gate.human_wait_total(scope)
    assert after > before, (
        f"hold 期间必须持续记人类等待 (before={before}, after={after})"
    )


# ── 5) 全局排队上限: hold 满员降级 deny ─────────────────────────

class _FakeSvc:
    def __init__(self, answer=True):
        self.calls = 0
        self.answer = answer

    async def request_permission(self, *a, **kw):
        self.calls += 1
        return self.answer


@pytest.fixture()
def _ask_command():
    # rm 不在 BANNED / SAFE → 命中 ask 级
    return {"command": "rm -rf /tmp/regress_hold_noop", "mode": "sandbox"}


async def test_gate_hold_queue_full_degrades_to_deny(monkeypatch, _ask_command):
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT_ACTION", "hold")
    monkeypatch.setenv("XIAOLEI_PERM_HOLD_QUEUE_MAX", "1")

    fake = _FakeSvc(True)
    import core.services.permission_service as ps
    monkeypatch.setattr(ps, "get_permission_service", lambda: fake)
    # 已经有 1 个在排队 (本调用进来后 pending=2 → 排队数 1 == max)
    monkeypatch.setattr(gate, "_ASK_PENDING", 1)
    try:
        outcome = await gate.check_tool_permission(
            "execute_shell", dict(_ask_command), ctx=None)
    finally:
        monkeypatch.setattr(gate, "_ASK_PENDING", 0)

    assert outcome.allowed is False, "排队满时必须降级拒绝"
    assert fake.calls == 0, "排队满时不应再弹窗"


async def test_gate_hold_queue_not_full_still_asks(monkeypatch, _ask_command):
    monkeypatch.setattr(cs_module, "PERM_TIMEOUT_ACTION", "hold")
    monkeypatch.setenv("XIAOLEI_PERM_HOLD_QUEUE_MAX", "3")

    fake = _FakeSvc(True)
    import core.services.permission_service as ps
    monkeypatch.setattr(ps, "get_permission_service", lambda: fake)
    monkeypatch.setattr(gate, "_ASK_PENDING", 1)
    try:
        outcome = await gate.check_tool_permission(
            "execute_shell", dict(_ask_command), ctx=None)
    finally:
        monkeypatch.setattr(gate, "_ASK_PENDING", 0)

    assert outcome.allowed is True
    assert fake.calls == 1
