"""回归守卫: 确认档位 — 危险标记载荷 / 回调自动放行 / chrome / argv / /confirm (Step ①)

根因/理由: 用户"确认按到烦" → 三档确认强度, 危险地板 (sudo/rm -rf/敏感路径/
local 出墙) 任何档位都不绕过。Step ① 纯加法, T0 零行为变化。
修复位置:
  - core/.../permission_gate.py check_tool_permission (dangerous_hint 下传)
  - core/services/{permission,clarification}_service.py (dangerous_hint 透传 + 双注入点)
  - cli/enhanced_cli.py _permission_ask_cb (非危险 + auto_approve → 回 "allow")
  - cli/tui_chrome.py status_lines (档位段) / cli.py (argv 不漏进任务串)
契约:
  - 危险操作的问题载荷必须带 _dangerous=True (rm -rf / local 出墙 / 敏感写 / priv)
  - 非危险操作不带 _dangerous (T1/T2 才据此自动放行; T0 恒弹)
  - 自动放行回的是 "allow" (单此一次), 不是 "allow_session" (不写会话记忆)
  - `--confirm-tier` 的值不能漏进真实任务串
"""
import pytest

from core.multi_agent_v2.tools import permission_gate
from core.multi_agent_v2.tools.permission_gate import check_tool_permission
from core.services.clarification_service import (
    get_clarification_service,
)
from core.services.permission_service import PermissionType


def _install_capture():
    """装一个把 question 载荷原样记下来的回调, 返回 (captures, service)。"""
    caps = []

    async def cb(question):
        caps.append(question or {})
        return "allow"

    svc = get_clarification_service()
    svc.set_permission_ask_callback(cb, requires_tty=False)
    return caps, svc


class TestGatePayloadMarker:
    """gate 的危险地板标记随问题载荷下传 (两个注入点都得带)。"""

    def _run(self, tool, args, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        monkeypatch.delenv("XIAOLEI_PERM_TIMEOUT_ACTION", raising=False)
        caps, svc = _install_capture()
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            res = loop.run_until_complete(check_tool_permission(tool, args, ctx=None))
        finally:
            loop.close()
        return res, caps, svc

    def test_destructive_shell_sets_marker(self, monkeypatch):
        res, caps, _ = self._run(
            "execute_shell", {"command": "rm -rf /tmp/x"}, monkeypatch)
        assert res.allowed is True and res.tier == "ask"
        assert caps and caps[-1].get("_dangerous") is True

    def test_nondestructive_shell_no_marker(self, monkeypatch):
        res, caps, _ = self._run(
            "execute_shell", {"command": "make build"}, monkeypatch)
        assert res.tier == "ask"
        assert caps and not caps[-1].get("_dangerous")

    def test_local_mode_sets_marker(self, monkeypatch):
        res, caps, _ = self._run(
            "execute_shell", {"command": "make build", "mode": "local"}, monkeypatch)
        assert res.tier == "ask"
        assert caps and caps[-1].get("_dangerous") is True

    def test_priv_sets_priv_and_dangerous(self, monkeypatch):
        res, caps, _ = self._run(
            "execute_shell", {"command": "sudo ls /root"}, monkeypatch)
        assert res.tier == "priv"
        assert caps and caps[-1].get("_priv") is True
        assert caps[-1].get("_dangerous") is True

    def test_sensitive_write_sets_marker(self, monkeypatch):
        res, caps, _ = self._run(
            "write_file", {"path": "/etc/hostname", "content": "x"}, monkeypatch)
        assert res.tier == "ask"
        assert caps and caps[-1].get("_dangerous") is True

    def test_normal_write_no_marker(self, monkeypatch):
        res, caps, _ = self._run(
            "write_file", {"path": "~/proj/out.md", "content": "x"}, monkeypatch)
        assert res.tier == "ask"
        assert caps and not caps[-1].get("_dangerous")

    def test_marker_survives_to_dict_replacement(self, monkeypatch):
        """第二个注入点: _permission_service 走 to_dict() 换问题, 标记仍要重注入。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        monkeypatch.delenv("XIAOLEI_PERM_TIMEOUT_ACTION", raising=False)
        caps, svc = _install_capture()
        assert svc._permission_service is not None, "默认应走 to_dict 注入点"
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            res = loop.run_until_complete(check_tool_permission(
                "write_file", {"path": "/etc/hostname", "content": "x"}, ctx=None))
        finally:
            loop.close()
        assert res.tier == "ask"
        assert caps and caps[-1].get("_dangerous") is True

    def test_marker_survives_initial_dict_path(self, monkeypatch):
        """第一个注入点: _permission_service=None 走初始 dict, 标记仍在。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        monkeypatch.delenv("XIAOLEI_PERM_TIMEOUT_ACTION", raising=False)
        caps, svc = _install_capture()
        monkeypatch.setattr(svc, "_permission_service", None)
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            res = loop.run_until_complete(check_tool_permission(
                "write_file", {"path": "/etc/hostname", "content": "x"}, ctx=None))
        finally:
            loop.close()
        assert res.tier == "ask"
        assert caps and caps[-1].get("_dangerous") is True


class TestCallbackAutoApprove:
    """真实 _permission_ask_cb: 非危险 + T1/T2 → 回 'allow' 不弹窗; 危险/T0 → 弹窗。"""

    @pytest.fixture(autouse=True)
    def _wire(self, monkeypatch):
        from cli import confirm_tier
        confirm_tier.set_tier(0)
        yield
        confirm_tier.set_tier(0)

    def _call_cb(self, monkeypatch, dangerous: bool, tier: int, captures):
        import sys
        import asyncio
        from cli import confirm_tier, enhanced_cli
        confirm_tier.set_tier(tier)

        # 让回调认为自己在 TTY 里 (否则直接回 None 走 unaskable)。
        monkeypatch.setattr(sys.stdin, "isatty", lambda *a, **k: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda *a, **k: True)
        # 弹窗被调 → 记一笔 (自动放行路径绝不该到这)。
        import cli.popups as popups
        orig = popups.confirm_permission

        async def fake_confirm(question, *, preview=None, **kw):
            captures.append(question)
            return "deny"
        monkeypatch.setattr(popups, "confirm_permission", fake_confirm)

        # 确保回调已注册 (走 enhanced_cli 的接线, 幂等)。
        enhanced_cli._import_core_services()
        svc = get_clarification_service()
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(svc.ask_permission(
                permission_type=PermissionType.CODE_EXECUTION,
                description="执行 make build?",
                dangerous_hint=dangerous,
            ))
        finally:
            loop.close()

    def test_t0_always_pops(self, monkeypatch):
        caps = []
        assert self._call_cb(monkeypatch, dangerous=False, tier=0, captures=caps) == "deny"
        assert len(caps) == 1, "T0 严格: 非危险也要弹窗"

    def test_t1_nondestructive_autopasses(self, monkeypatch):
        caps = []
        assert self._call_cb(monkeypatch, dangerous=False, tier=1, captures=caps) == "allow"
        assert len(caps) == 0, "T1 非危险 shell 闸: 自动放行不弹窗"

    def test_t1_destructive_still_pops(self, monkeypatch):
        caps = []
        assert self._call_cb(monkeypatch, dangerous=True, tier=1, captures=caps) == "deny"
        assert len(caps) == 1, "危险地板: T1 仍弹窗"

    def test_t2_nondestructive_autopasses(self, monkeypatch):
        caps = []
        assert self._call_cb(monkeypatch, dangerous=False, tier=2, captures=caps) == "allow"
        assert len(caps) == 0

    def test_t2_destructive_autopasses(self, monkeypatch):
        """T2 自动模式: 危险命令亦放行, 危险地板不再弹窗 (2026-11-21 语义变更)."""
        caps = []
        assert self._call_cb(monkeypatch, dangerous=True, tier=2, captures=caps) == "allow"
        assert len(caps) == 0, "T2 危险命令自动放行, 不应到弹窗"


class TestChromeTierSegment:
    def test_tier_rendered_when_set(self):
        from cli import confirm_tier, tui_chrome
        confirm_tier.set_tier(1)
        info = tui_chrome.ChromeInfo(mode="默认",
                                     confirm_tier=confirm_tier.tier_label())
        lines = tui_chrome.status_lines(160, info)
        flat = " ".join(t for line in lines for _, t in line)
        # 2026-11-11 迁移: 旧断言 "仅危险确认" → 模式式文案 "构建模式"
        assert "调试模式" in flat
        confirm_tier.set_tier(0)

    def test_tier_absent_when_strict(self):
        """2026-11-11 语义迁移 (原契约: T0 tier_label()=='' 且底栏裁掉不占位):
        模式式展示后 T0 渲染为 "规划模式" 常显; 迁移断言 = T0 段是规划模式,
        且调试/自动两个模式的文案缺席 (段内只有当前档)。"""
        from cli import confirm_tier, tui_chrome
        confirm_tier.set_tier(0)
        assert confirm_tier.tier_label() == "规划模式"
        info = tui_chrome.ChromeInfo(mode="默认",
                                     confirm_tier=confirm_tier.tier_label())
        lines = tui_chrome.status_lines(160, info)
        flat = " ".join(t for line in lines for _, t in line)
        assert "规划模式" in flat
        assert "调试模式" not in flat
        assert "自动模式" not in flat


class TestScriptArgvNoLeak:
    """`--confirm-tier` 的值不能漏进真实任务串 (同 --log-file 口径)。"""

    @staticmethod
    def _root_cli():
        """根 cli.py (被 cli/ 包遮蔽) 走 spec 加载, 与 test_regress_cli_single_entry 同款。"""
        import importlib.util
        import sys
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location(
            "_xiaolei_confirm_tier_argv_test", root / "cli.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_xiaolei_confirm_tier_argv_test"] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_value_flag_skipped(self):
        root = self._root_cli()
        extra, log, nocon = root._parse_script_argv(
            ["--confirm-tier", "2", "分析这个项目"])
        assert extra == ["分析这个项目"], f"值漏进任务串: {extra}"
        assert root._extract_tier_arg(["--confirm-tier", "2", "x"]) == "2"

    def test_equals_form(self):
        root = self._root_cli()
        extra, _, _ = root._parse_script_argv(["--confirm-tier=auto", "任务"])
        assert extra == ["任务"]
        assert root._extract_tier_arg(["--confirm-tier=auto", "任务"]) == "auto"

    def test_trailing_flag_no_value(self):
        root = self._root_cli()
        # 值 flag (同 --log-file 口径): 有下一个 token 才消费; 尾上裸 flag 不吞任务。
        extra, _, _ = root._parse_script_argv(["任务", "--confirm-tier"])
        assert extra == ["任务"]
        assert root._extract_tier_arg(["任务", "--confirm-tier"]) is None

    def test_apply_launch_from_arg(self):
        root = self._root_cli()
        from cli import confirm_tier
        got = confirm_tier.apply_launch(root._extract_tier_arg(["--confirm-tier", "1"]))
        assert got == 1
        confirm_tier.set_tier(0)


class TestHandleConfirm:
    def _handler(self):
        from cli.handlers.session_handler import SessionHandler
        import types
        return SessionHandler(cli=types.SimpleNamespace())

    def _parsed(self, action="", remaining=""):
        from cli.command_parser import ParsedCommand
        pc = ParsedCommand()
        pc.action = action
        pc.remaining = remaining
        return pc

    def test_no_arg_shows_current(self, capsys):
        from cli import confirm_tier
        confirm_tier.set_tier(2)
        out = self._handler().handle_confirm(self._parsed())
        captured = capsys.readouterr()
        assert out is None
        assert "T2" in captured.out
        confirm_tier.set_tier(0)

    def test_valid_arg_sets(self, capsys):
        from cli import confirm_tier
        self._handler().handle_confirm(self._parsed(action="1"))
        assert confirm_tier.get_tier() == 1
        capsys.readouterr()
        confirm_tier.set_tier(0)

    def test_invalid_arg_noop(self, capsys):
        from cli import confirm_tier
        confirm_tier.set_tier(0)
        out = self._handler().handle_confirm(self._parsed(action="banana"))
        assert confirm_tier.get_tier() == 0, "非法档位不许污染当前档"
        capsys.readouterr()
