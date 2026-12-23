"""回归守卫: 权限三态授权 + 会话记忆 (2026-10-08 T1, 对标 OpenCode 三态授权)

根因: 权限拍只有二元 y/n, 反复问同一目录/同一命令很烦; OpenCode 的
Request() 三态 (Grant / GrantPersistant / Deny) + sessionPermissions 免问名单
(键 = 工具+动作+会话+目录) 解决了这一点, 我们此前完全没有。
修复位置:
  - core/services/clarification_service.py  ask_permission 返回
    True/False | "allow" | "allow_session" | "deny" | None + normalize_permission_answer
  - core/services/permission_service.py + cli/permission_service.py (双拷贝同步)
    request_permission 消费三态, 新增 _session_memory_key (类型+归一化目录) 会话记忆
契约:
  - "allow"        → 仅本次放行, 不入会话名单
  - "allow_session" → 放行且同键(同目录)后续免问, 异键再问
  - "deny"         → 拒绝, 不缓存
  - None           → 无法询问: unaskable_policy="rule"(默认, 既有回退) / "allow"(闸用)
"""
import pytest

from core.services.clarification_service import (
    ClarificationService,
    get_clarification_service,
    normalize_permission_answer,
)
from core.services.permission_service import (
    PermissionDecision,
    PermissionResponse,
    PermissionService,
    PermissionType,
)

BOTH_MODULES = ["core.services.permission_service", "cli.permission_service"]


def _cs():
    return get_clarification_service()


def _install(cb):
    _cs().set_permission_ask_callback(cb, requires_tty=False)
    return _cs()


class TestNormalizeAnswer:
    def test_canonical_tokens(self):
        assert normalize_permission_answer("allow_session") == "allow_session"
        assert normalize_permission_answer("allow") == "allow"
        assert normalize_permission_answer("deny") == "deny"
        assert normalize_permission_answer(True) == "allow"
        assert normalize_permission_answer(False) == "deny"
        assert normalize_permission_answer(None) is None
        assert normalize_permission_answer("胡言乱语") is None

    async def test_ask_permission_passes_string_through(self):
        cs = ClarificationService()

        async def cb(question):
            return "allow_session"

        cs.set_permission_ask_callback(cb, requires_tty=False)
        out = await cs.ask_permission(
            permission_type=PermissionType.WRITE_FILE, description="写入文件: /tmp/x"
        )
        assert out == "allow_session"


class TestTriStateDecisions:
    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_allow(self, modpath, monkeypatch):
        import importlib

        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType
        calls = []

        async def cb(q):
            calls.append(q)
            return "allow"

        _install(cb)
        svc = mod.PermissionService(mode="default")
        assert await svc.request_permission(
            PT.WRITE_FILE, target="/tmp/x", reason="T1"
        ) is True
        assert len(calls) == 1

    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_allow_session_then_same_dir_free_then_other_dir_asks(
        self, modpath, monkeypatch
    ):
        import importlib

        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType
        calls = []

        async def cb(q):
            calls.append(q)
            return "allow_session"

        _install(cb)
        svc = mod.PermissionService(mode="default")

        assert await svc.request_permission(
            PT.WRITE_FILE, target="/tmp/x", reason="T1"
        ) is True
        assert len(calls) == 1

        # 同键 (同目录 /tmp) → 免问
        assert await svc.request_permission(
            PT.WRITE_FILE, target="/tmp/y", reason="T1"
        ) is True
        assert len(calls) == 1, "allow_session 后同键必须免问"

        # 异键 (/var/lib) → 再问一次
        assert await svc.request_permission(
            PT.WRITE_FILE, target="/var/lib/z", reason="T1"
        ) is True
        assert len(calls) == 2, "异键必须重新询问"

    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_deny(self, modpath, monkeypatch):
        import importlib

        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType
        calls = []

        async def cb(q):
            calls.append(q)
            return "deny"

        _install(cb)
        svc = mod.PermissionService(mode="default")
        assert await svc.request_permission(
            PT.WRITE_FILE, target="/tmp/x", reason="T1"
        ) is False
        assert len(calls) == 1

        # 拒绝不进会话名单 → 下次仍要问
        assert await svc.request_permission(
            PT.WRITE_FILE, target="/tmp/y", reason="T1"
        ) is False
        assert len(calls) == 2

    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_bool_still_works(self, modpath, monkeypatch):
        import importlib

        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType

        async def yes(q):
            return True

        _install(yes)
        svc = mod.PermissionService(mode="default")
        assert await svc.request_permission(
            PT.WRITE_FILE, target="/tmp/bool-yes"
        ) is True


class TestUnaskablePolicy:
    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_default_rule_policy_unchanged(self, modpath, monkeypatch):
        import importlib

        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType
        _install(None)
        svc = mod.PermissionService(mode="default")
        # WRITE_FILE: PROMPT + require_confirmation → 无法询问 → DENY (老语义不许改坏)
        assert await svc.request_permission(
            PT.WRITE_FILE, target="/tmp/x"
        ) is False
        # READ_FILE: PROMPT + require_confirmation=False → ALLOW
        assert await svc.request_permission(
            PT.READ_FILE, target="/tmp/x"
        ) is True

    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_allow_policy_lets_unaskable_through(self, modpath, monkeypatch):
        import importlib

        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType
        _install(None)
        svc = mod.PermissionService(mode="default")
        assert await svc.request_permission(
            PT.WRITE_FILE,
            target="/tmp/x",
            unaskable_policy="allow",
        ) is True


class TestSessionKeyNormalization:
    def test_path_target_collapses_to_directory(self):
        svc = PermissionService(mode="default")
        k1 = svc._session_memory_key(PermissionType.WRITE_FILE, "/tmp/a/b.txt")
        k2 = svc._session_memory_key(PermissionType.WRITE_FILE, "/tmp/a/c.md")
        assert k1 == k2 == "write_file|/tmp/a"

    def test_command_target_not_collapsed(self):
        svc = PermissionService(mode="default")
        k1 = svc._session_memory_key(PermissionType.CODE_EXECUTION, "ls -la")
        k2 = svc._session_memory_key(PermissionType.CODE_EXECUTION, "rm -rf build")
        assert k1 != k2, "不同命令不得互相豁免"
        assert k1 == "code_execution|ls -la"

    def test_reset_session_clears_memory(self):
        svc = PermissionService(mode="default")
        from datetime import datetime

        key = svc._session_memory_key(PermissionType.WRITE_FILE, "/tmp/a/b.txt")
        svc._session_permissions[key] = PermissionResponse(
            permission_type=PermissionType.WRITE_FILE,
            decision=PermissionDecision.ALLOW,
            granted_at=datetime.now(),
        )
        assert key in svc._session_permissions
        svc.reset_session()
        assert key not in svc._session_permissions


class TestPermissionHeaderCopy:
    """T1 (2026-11-06): 权限弹窗必须把「选 session 的差异」说透。

    根因: 三态选项 label 只是 允许/本次会话允许/拒绝, 用户不知道选 2 的
    好处 → allow_session 选择率趋零, 体验退化成二选一。
    """

    def test_default_header_carries_session_diff_note(self):
        from cli.popups import _PERMISSION_HEADER_NOTE, _PERMISSION_CHOICES
        assert "本会话" in _PERMISSION_HEADER_NOTE
        assert "不再问" in _PERMISSION_HEADER_NOTE
        # 三态选项的 description 各自说清语义 (选项层冗余提示, 不依赖 header)
        descs = [d for _, _, d in _PERMISSION_CHOICES]
        assert any("不再问" in d for d in descs), "allow_session 选项必须自带免问说明"

    def test_confirm_permission_falls_back_to_default_header(self):
        """confirm_permission 未显式传 header 时, 弹窗标题带 session 差异说明。"""
        import cli.popups as popups

        # 非 TTY → 直接返回 None (不弹窗), 但 header 归一逻辑仍可纯函数验证
        src = open(popups.__file__, encoding="utf-8").read()
        # 关键行: header 缺省取 _PERMISSION_HEADER_NOTE (不是固定 "权限请求")
        assert '_PERMISSION_HEADER_NOTE' in src
        assert 'or _PERMISSION_HEADER_NOTE' in src

    def test_enhanced_cli_does_not_override_header(self):
        """CLI 注入点不得显式传 header='权限请求' (会盖掉差异说明)。"""
        src = open("cli/enhanced_cli.py", encoding="utf-8").read()
        assert "confirm_permission(qtext, preview=pv, header=" not in src, \
            "显式传 header 会丢掉 session 差异说明, 必须走默认值"
