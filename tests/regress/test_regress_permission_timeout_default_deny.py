"""回归守卫: T5 权限确认超时默认拒绝 (2026-10-08 T5, 修 OpenCode 死等挂起坑)

根因: OpenCode internal/permission/permission.go 的 Request() 是裸
`<-respCh` 死等, 无超时无默认 → 权限 UI 无响应就永久挂起, 整个 agent 卡死。
修复位置:
  - core/services/clarification_service.py ask_permission
    asyncio.wait_for(回调, PERM_TIMEOUT) → 超时返回 "deny" (默认拒绝)
  - PERM_TIMEOUT 模块级常量 (默认 60s), 测试可直接 monkeypatch 注入短值
契约:
  - 慢回调 + 短超时 → 返回 "deny" (默认拒绝, 绝不放行)
  - 正常回调 (快于超时) 行为不变: True/False/三态串照常透传
  - 超时必须打 warning 日志且文案含"超时"
"""
import importlib
import pytest

import core.services.clarification_service as cs_module
from core.services.clarification_service import (
    PERM_DENY,
    ClarificationService,
    get_clarification_service,
)


class TestTimeoutDefaultDeny:
    async def test_slow_callback_times_out_to_deny(self, monkeypatch):
        import asyncio
        monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 0.05)
        cs = ClarificationService()

        async def slow_cb(q):
            await asyncio.sleep(1.0)  # 远超 0.05s 超时
            return "allow"

        cs.set_permission_ask_callback(slow_cb, requires_tty=False)
        out = await cs.ask_permission(
            permission_type=None, description="超时用例"
        )
        assert out == PERM_DENY, "超时必须默认拒绝, 不得放行"

    async def test_fast_callback_not_affected_by_timeout(self, monkeypatch):
        import asyncio
        monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 5.0)
        cs = ClarificationService()

        async def fast_cb(q):
            await asyncio.sleep(0.01)
            return "allow_session"

        cs.set_permission_ask_callback(fast_cb, requires_tty=False)
        out = await cs.ask_permission(
            permission_type=None, description="快回调用例"
        )
        assert out == "allow_session", "快于超时的回调行为不变"

    async def test_default_bool_still_passthrough_on_timeout_path(self, monkeypatch):
        import asyncio
        monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 0.05)
        cs = ClarificationService()

        async def slow_bool(q):
            await asyncio.sleep(1.0)
            return True

        cs.set_permission_ask_callback(slow_bool, requires_tty=False)
        out = await cs.ask_permission(permission_type=None, description="x")
        assert out == PERM_DENY, "超时不关心回调本要返回 True, 一律拒绝"


class TestPermissiveModuleConstant:
    def test_perm_timeout_is_module_level_injectable(self, monkeypatch):
        # 单一来源: 测试可注入短超时, 证明它确实从模块读而非写死 60s
        orig = cs_module.PERM_TIMEOUT
        assert orig == 60.0
        monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 0.001)
        assert cs_module.PERM_TIMEOUT == 0.001

    def test_timeout_constant_single_source(self):
        # ask_permission 内的 wait_for 必须引用模块常量, 不得另写死字面量
        import inspect
        src = inspect.getsource(ClarificationService.ask_permission)
        assert "PERM_TIMEOUT" in src, "超时必须走模块级单一来源常量"
        # 不得在方法内直接写死 60 这类字面量
        assert "timeout=60" not in src


class TestTimeoutMessage:
    async def test_timeout_logs_deny_semantics(self, monkeypatch):
        import asyncio
        import logging
        monkeypatch.setattr(cs_module, "PERM_TIMEOUT", 0.05)
        cs = ClarificationService()

        async def slow_cb(q):
            await asyncio.sleep(0.2)
            return "allow"

        cs.set_permission_ask_callback(slow_cb, requires_tty=False)

        records = []
        cap = logging.Handler()
        cap.emit = lambda record: records.append(record.getMessage())
        cs_module.logger.addHandler(cap)
        try:
            out = await cs.ask_permission(
                permission_type=None, description="超时文案用例"
            )
        finally:
            cs_module.logger.removeHandler(cap)
        assert out == PERM_DENY
        joined = "\n".join(records)
        assert "超时" in joined, "超时日志必须含'超时'字样提示用户"
