"""回归守卫: T6 取消清单回传 LLM — 一条拒绝不再"整批盲灭", 被牵连调用逐个点名
(2026-11-09 plan 包②, 考题 cdd6e9ae: T6 一条拒全灭, LLM 拿不到"哪些被牵连")

根因: 旧 T6 批内取消回传的是裸"已取消"文案 — LLM 不知道本回合还有哪些并行调用
被牵连取消, 只能盲猜或重试已灭的操作。
修复位置:
  - core/multi_agent_v2/tools/permission_gate.py
    mark_batch_denied 初始化 ctx._perm_canceled_tools=[];
    两个取消分支 (锁前/锁内) 追加 tool_name; GateOutcome.canceled_tools 字段;
    denial_result 带 canceled_tools; canceled_result 兼容新字段 (原调用签名不变);
    _canceled_message 文案: 有清单 → 点名 "被牵连取消的调用: a, b"。
契约:
  - 拒绝后第 2 个调用: canceled=True + canceled_tools=[首个被拒/被牵连的调用名]
  - 第 3 个: 清单累积 (两个调用名都在)
  - 文案含清单 (LLM 可直接看到牵连范围)
  - reset_batch_flag 清空清单 (下一批重新开始, 不串批)
  - denied 结果 (denial_result) 带 canceled_tools 字段 (默认空, 兼容旧调用)
"""
import pytest

from core.multi_agent_v2.tools.permission_gate import (
    canceled_result,
    check_tool_permission,
    denial_result,
    mark_batch_denied,
    reset_batch_flag,
)
from core.services.clarification_service import get_clarification_service


class _FakeCtx:
    def __init__(self):
        self._perm_batch_denied = False


def _install(cb):
    get_clarification_service().set_permission_ask_callback(cb, requires_tty=False)


class TestCanceledToolListBack:
    """取消清单: 追加 / 累积 / 文案点名 / reset 清空"""

    async def test_second_call_lists_first_denied(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)

        async def deny_cb(q):
            return "deny"

        _install(deny_cb)
        ctx = _FakeCtx()
        out1 = await check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=ctx)
        assert out1.allowed is False
        # 第 2 个调用: 取消 + 清单点名第 1 个
        out2 = await check_tool_permission(
            "execute_shell", {"command": "npm install"}, ctx=ctx)
        assert out2.canceled is True
        assert out2.canceled_tools == ["execute_shell"], (
            "清单必须列出被牵连的调用 (第 1 个被拒的)")
        assert "execute_shell" in out2.message, "文案必须点名牵连调用"

    async def test_list_accumulates_across_calls(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)

        async def deny_cb(q):
            return "deny"

        _install(deny_cb)
        ctx = _FakeCtx()
        out1 = await check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=ctx)
        assert out1.allowed is False
        out2 = await check_tool_permission(
            "write_file", {"path": "/tmp/x"}, ctx=ctx)
        assert out2.canceled is True
        out3 = await check_tool_permission(
            "execute_shell", {"command": "npm install"}, ctx=ctx)
        assert out3.canceled is True
        assert out3.canceled_tools == ["execute_shell", "write_file"], (
            "清单累积被牵连的调用 (去重: 同名工具不重复入清单)")
        # 文案点名其它牵连调用 (本调用自身不在展示位 — 同名的已去重)
        assert "write_file" in out3.message

    async def test_reset_clears_list(self, monkeypatch):
        """reset_batch_flag 清 denied + 清清单 — 下一批从零开始, 不串批。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)

        async def deny_cb(q):
            return "deny"

        _install(deny_cb)
        ctx = _FakeCtx()
        await check_tool_permission("execute_shell", {"command": "make build"}, ctx=ctx)
        assert getattr(ctx, "_perm_canceled_tools", []) == ["execute_shell"]
        reset_batch_flag(ctx)
        assert getattr(ctx, "_perm_canceled_tools", None) in ([], None), \
            "reset 必须清空取消清单"

        async def allow_cb(q):
            return "allow"

        _install(allow_cb)
        out = await check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=ctx)
        assert out.allowed is True, "reset 后恢复询问"
        assert out.canceled_tools == []

    async def test_priv_deny_also_lists(self, monkeypatch):
        """提权降问拒绝同样走 T6 清单 (priv 分支 mark_batch_denied + 入清单)。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)

        async def deny_cb(q):
            return "deny"

        _install(deny_cb)
        ctx = _FakeCtx()
        out1 = await check_tool_permission(
            "execute_shell", {"command": "sudo ls /root"}, ctx=ctx)
        assert out1.allowed is False and out1.tier == "priv"
        out2 = await check_tool_permission(
            "execute_shell", {"command": "npm install"}, ctx=ctx)
        assert out2.canceled is True
        assert out2.canceled_tools == ["execute_shell"]


class TestResultShapes:
    """denial_result / canceled_result 的结构化字段 (兼容旧调用, 新增 canceled_tools)"""

    def test_denial_result_has_canceled_tools_key(self, monkeypatch):
        from core.multi_agent_v2.tools.permission_gate import GateOutcome
        out = GateOutcome(allowed=False, tier="ask", asked=True)
        res = denial_result("execute_shell", {"command": "make build"}, out)
        assert res["result"]["canceled_tools"] == [], "默认空清单 (旧调用方零改动)"
        assert res["result"]["permission_denied_by_user"] is True
        assert res["result"]["permission_canceled"] is False

    def test_canceled_result_back_compat_no_arg(self):
        """旧调用签名 (不带清单) 仍合法 — 字段默认空, 语义不变。"""
        res = canceled_result("write_file", {"path": "/tmp/x"})
        assert res["success"] is False
        assert res["result"]["permission_canceled"] is True
        assert res["result"]["canceled_tools"] == []

    def test_canceled_result_with_list(self):
        res = canceled_result(
            "execute_shell", {"command": "npm install"},
            canceled_tools=["make_build", "write_file"])
        assert res["result"]["canceled_tools"] == ["make_build", "write_file"]
        assert "make_build" in res["result"]["error"] and "write_file" in res["result"]["error"]

    def test_denial_result_carries_ctx_list(self, monkeypatch):
        """denial_result(ctx=...) 时从 ctx 取累积清单 (T6 回传 LLM 的通道)。"""
        from core.multi_agent_v2.tools.permission_gate import GateOutcome
        ctx = _FakeCtx()
        ctx._perm_canceled_tools = ["a_tool", "b_tool"]
        out = GateOutcome(allowed=False, tier="ask", asked=True,
                          canceled_tools=["a_tool", "b_tool"])
        res = denial_result("c_tool", {"command": "x"}, out, ctx=ctx)
        assert res["result"]["canceled_tools"] == ["a_tool", "b_tool"]
