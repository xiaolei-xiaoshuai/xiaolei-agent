"""回归守卫: permission_service PROMPT 分支三态询问接线 (2026-10-07 P0)

根因: core/services/permission_service.py 与 cli/permission_service.py 的
request_permission PROMPT 分支调用 cs.ask_permission(...) — ClarificationService
上并无该方法 → AttributeError 被裸 except 吞掉 → 语义静默退化为
"require_confirmation→DENY else ALLOW"，用户授权回调永远不生效 (死路径)。
修复位置:
  - core/services/clarification_service.py  新增 ask_permission 三态
    (True=允许 / False=拒绝 / None=无法询问) + set_permission_ask_callback 注册器
  - core/services/permission_service.py:418 + cli/permission_service.py:418  三态判断
  - cli/enhanced_cli.py::_import_core_services  注册 CLI 层回调 (注册链守卫见文末)
无回调时的回退语义必须保持不变: require_confirmation→DENY else ALLOW。
"""
import importlib

import pytest

from core.services.clarification_service import (
    ClarificationService,
    get_clarification_service,
)

BOTH_MODULES = [
    "core.services.permission_service",
    "cli.permission_service",
]


class TestClarificationAskPermission:
    """ClarificationService.ask_permission 三态契约 (修复前红: 方法不存在)"""

    def test_clarification_service_exposes_ask_permission(self):
        assert hasattr(ClarificationService, "ask_permission"), (
            "死路径根因: permission_service 调用的 cs.ask_permission 不存在"
        )
        assert hasattr(ClarificationService, "set_permission_ask_callback")

    async def test_no_callback_returns_none(self):
        from core.services.permission_service import PermissionType

        cs = ClarificationService()
        out = await cs.ask_permission(
            permission_type=PermissionType.WRITE_FILE,
            description="写入文件: /tmp/x",
            reason="回归测试",
        )
        assert out is None, "无回调必须返回 None (= 无法询问)"

    async def test_callback_true_passthrough_and_question_shape(self):
        from core.services.permission_service import PermissionType

        cs = ClarificationService()
        seen = {}

        async def cb(question):
            seen.update(question)
            return True

        cs.set_permission_ask_callback(cb)
        out = await cs.ask_permission(
            permission_type=PermissionType.WRITE_FILE,
            description="写入文件: /tmp/x",
            reason="回归测试",
        )
        assert out is True
        # description / reason 永远随问题携带; question 文本存在
        assert seen.get("description") == "写入文件: /tmp/x"
        assert seen.get("reason") == "回归测试"
        assert seen.get("question")

    async def test_callback_false_passthrough(self):
        from core.services.permission_service import PermissionType

        cs = ClarificationService()

        async def cb(question):
            return False

        cs.set_permission_ask_callback(cb)
        out = await cs.ask_permission(
            permission_type=PermissionType.WRITE_FILE,
            description="写入文件: /tmp/x",
        )
        assert out is False

    async def test_callback_raise_returns_none(self):
        from core.services.permission_service import PermissionType

        cs = ClarificationService()

        async def cb(question):
            raise RuntimeError("回调炸了")

        cs.set_permission_ask_callback(cb)
        out = await cs.ask_permission(
            permission_type=PermissionType.WRITE_FILE,
            description="写入文件: /tmp/x",
        )
        assert out is None, "回调异常 → 记日志并返回 None (无法询问)"


def _cs():
    """permission_service 内部解析到的同一个 ClarificationService 单例。"""
    return get_clarification_service()


@pytest.mark.parametrize("modpath", BOTH_MODULES)
class TestRequestPermissionTriState:
    """两份 permission_service 的 request_permission 三态接线 (核心 + cli 双拷贝)"""

    def _svc(self, mod, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        return mod.PermissionService(mode="default")

    async def test_no_callback_prompt_rule_denies(self, modpath, monkeypatch):
        mod = importlib.import_module(modpath)
        monkeypatch.setattr(_cs(), "_permission_ask_callback", None, raising=False)
        svc = self._svc(mod, monkeypatch)
        # WRITE_FILE 规则: PROMPT + require_confirmation=True → 无法询问 → DENY
        got = await svc.request_permission(
            mod.PermissionType.WRITE_FILE, target="/tmp/x", reason="回归"
        )
        assert got is False

    async def test_no_callback_non_confirm_rule_allows(self, modpath, monkeypatch):
        mod = importlib.import_module(modpath)
        monkeypatch.setattr(_cs(), "_permission_ask_callback", None, raising=False)
        svc = self._svc(mod, monkeypatch)
        # READ_FILE 规则: PROMPT + require_confirmation=False → 无法询问 → ALLOW
        # (既有回退语义不得被三态修复改变)
        got = await svc.request_permission(
            mod.PermissionType.READ_FILE, target="/tmp/x", reason="回归"
        )
        assert got is True

    async def test_callback_true_allows(self, modpath, monkeypatch):
        mod = importlib.import_module(modpath)

        async def cb(question):
            return True

        monkeypatch.setattr(_cs(), "_permission_ask_callback", cb, raising=False)
        svc = self._svc(mod, monkeypatch)
        got = await svc.request_permission(
            mod.PermissionType.WRITE_FILE, target="/tmp/x", reason="回归"
        )
        assert got is True

    async def test_callback_false_denies(self, modpath, monkeypatch):
        mod = importlib.import_module(modpath)

        async def cb(question):
            return False

        monkeypatch.setattr(_cs(), "_permission_ask_callback", cb, raising=False)
        svc = self._svc(mod, monkeypatch)
        got = await svc.request_permission(
            mod.PermissionType.WRITE_FILE, target="/tmp/x", reason="回归"
        )
        assert got is False


class TestCliRegistrationWiring:
    """CLI 注入链守卫: enhanced_cli 必须注册两个回调 (只查源码, 不导入重模块)"""

    def _import_core_services_src(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        return (root / "cli" / "enhanced_cli.py").read_text(encoding="utf-8")

    def test_permission_ask_callback_registered(self):
        src = self._import_core_services_src()
        assert "set_permission_ask_callback" in src, "CLI 未注册权限询问回调"

    def test_fallback_ask_user_callback_registered(self):
        src = self._import_core_services_src()
        assert "get_fallback_handler" in src and "ask_user_callback" in src, (
            "CLI 未注册 fallback 询问回调"
        )
