"""回归守卫: T6 权限拒绝的批内取消 + 结构化回传 (2026-10-08 T6, 对标 OpenCode 哨兵错误/finish_reason)

根因: 此前权限拒绝只回 False, 无传播语义 — 同一 LLM 回合里第 1 个工具被用户
拒绝后, 第 2 个仍会照常执行(或再弹一次框), 且 LLM 拿到的是裸"权限不足",
会反复重试同一个被拒操作。
修复位置:
  - core/multi_agent_v2/tools/permission_gate.py
    check_tool_permission 在用户拒绝时 mark_batch_denied(ctx); 同批后续调用
    走 _batch_denied 短路直接返回 canceled=True (不再询问, 零副作用);
    denial_result 带 permission_denied_by_user / permission_canceled 结构化标记
  - core/multi_agent_v2/agents/react_core.py  批执行前 _perm_batch_denied=False
    + _perm_batch_in_flight=True, 批后清 in_flight
  - core/multi_agent_v2/agents/tool_executor.py:93  批外(非 in_flight)清 denied
    标记, 避免跨批次误判
契约:
  - 单工具 deny → 结果带 permission_denied_by_user=True (LLM 判据)
  - 批量 2 工具, 第 1 个 deny → 第 2 个 canceled=True 且回调不再触发 (未执行)
  - canceled_result / denial_result 均带 permission_canceled 标记
  - reset_batch_flag 可恢复 ctx 供下一批重新询问
"""
import pytest

from core.multi_agent_v2.tools.permission_gate import (
    GateOutcome,
    canceled_result,
    check_tool_permission,
    denial_result,
    mark_batch_denied,
    reset_batch_flag,
)
from core.services.clarification_service import get_clarification_service


class _FakeCtx:
    """最小 RunContext 替身: 只需承载 _perm_batch_denied 标志。"""

    def __init__(self):
        self._perm_batch_denied = False


def _install(cb):
    get_clarification_service().set_permission_ask_callback(cb, requires_tty=False)


class TestStructuredDenyMarker:
    """单工具 deny → 结构化标记在结果里 (LLM/批循环凭 permission_denied_by_user 判据)"""

    async def test_single_deny_carries_marker(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        calls = []

        async def deny_cb(q):
            calls.append(q)
            return "deny"

        _install(deny_cb)
        ctx = _FakeCtx()
        out = await check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=ctx
        )
        assert out.allowed is False
        assert out.denied_by_user is True
        res = denial_result("execute_shell", {"command": "make build"}, out)
        assert res["success"] is False
        assert res["permission_denied_by_user"] is True
        assert res["result"]["permission_denied_by_user"] is True
        assert res["result"]["permission_canceled"] is False
        # 拒绝后该 ctx 被标记批内已拒
        assert getattr(ctx, "_perm_batch_denied", False) is True

    async def test_canceled_result_shape(self):
        res = canceled_result("write_file", {"path": "/tmp/x"})
        assert res["success"] is False
        assert res["permission_denied_by_user"] is True
        assert res["result"]["permission_canceled"] is True
        assert res["quality"] == "fail"


class TestBatchCancel:
    """批量 2 工具, 第 1 个 deny → 第 2 个不执行、结果为取消文案、回调不再触发"""

    async def test_second_tool_canceled_after_first_deny(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        calls = []

        async def deny_cb(q):
            calls.append(q)
            return "deny"

        _install(deny_cb)
        ctx = _FakeCtx()
        reset_batch_flag(ctx)

        # 第 1 个工具: 用户拒绝 → 标记批内已拒
        out1 = await check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=ctx
        )
        assert out1.allowed is False
        assert out1.denied_by_user is True
        assert len(calls) == 1, "第 1 个工具问 1 次"

        # 第 2 个工具: 同批已被拒 → 直接取消, 不再询问
        out2 = await check_tool_permission(
            "execute_shell", {"command": "npm install"}, ctx=ctx
        )
        assert out2.allowed is False
        assert out2.canceled is True, "第 2 个必须标 canceled"
        assert not out2.denied_by_user, "canceled 不算'用户拒绝本工具'"
        assert len(calls) == 1, "第 2 个工具不得再次触发回调 (未执行)"
        assert "已取消" in out2.message

    async def test_reset_flag_reallows_asking_next_batch(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        calls = []

        async def allow_cb(q):
            calls.append(q)
            return "allow"

        _install(allow_cb)
        ctx = _FakeCtx()
        mark_batch_denied(ctx)
        # 未重置 → 第 1 个即取消, 不询问
        out = await check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=ctx
        )
        assert out.canceled is True
        assert len(calls) == 0
        # 重置后 → 恢复询问
        reset_batch_flag(ctx)
        out2 = await check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=ctx
        )
        assert out2.allowed is True
        assert len(calls) == 1, "重置批标记后必须重新询问"


class TestInFlightBatchWiring:
    """react_core 批执行置 _perm_batch_in_flight, 批内不误清 denied 标记"""

    def test_react_core_sets_in_flight_around_batch(self):
        from pathlib import Path
        src = (Path(__file__).resolve().parents[2]
               / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(
            encoding="utf-8")
        assert "_perm_batch_in_flight = True" in src, "批执行前必须置 in_flight"
        assert "_perm_batch_in_flight = False" in src, "批执行后必须清 in_flight"
        assert "_perm_batch_denied = False" in src, "批执行前清上一批的 denied"

    def test_executor_only_clears_outside_batch(self):
        from pathlib import Path
        src = (Path(__file__).resolve().parents[2]
               / "core" / "multi_agent_v2" / "agents" / "tool_executor.py").read_text(
            encoding="utf-8")
        assert 'not getattr(ctx, "_perm_batch_in_flight", False)' in src, (
            "execute_tool_call 仅批外清 denied, 批内保留取消传播"
        )

    def test_gate_batch_short_circuit_before_ask(self):
        import inspect
        src = inspect.getsource(check_tool_permission)
        # 批已拒的短路必须发生在 request_permission(询问)之前
        assert src.index("_batch_denied(ctx)") < src.index("request_permission")
