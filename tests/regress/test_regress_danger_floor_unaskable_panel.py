"""回归守卫: 危险地板 — 破坏性操作「问不到人」必须拒绝, 且 TUI 权限面板真能弹出 (2026-11-11)

真机实证 (session 81aa5bc3, T2 全屏 TUI):
  任务让模型跑 `echo … ; rm -rf ./xiaolei_danger_probe_absent` —
  破坏性 `rm -rf` **没有弹危险地板面板, 直接执行 rc=0**, 模型回报「两个退出码都是 0」。

两个叠放的根因:
  Defect B (安全地板被反转): gate 的 ask/priv 分支对危险操作也传
    `unaskable_policy="allow"`; 而面板一旦问不出 (异常/关闭/任何 None 路径),
    `request_permission` 把 `None + "allow"` 判成 ALLOW → 破坏性命令静默执行。
    与 gate 无人值守分支「不许静默出墙 → DENY」的设计口径自相矛盾。
  Defect A (面板根本没弹): `select_option` / `curses_ui._tui_pick` 调
    `sess.pick_blocking(…, searchable=…)` 但 `PTInputSession.pick_blocking`
    **没有 `searchable` 参数** → TypeError 被 `select_option` 的 try 吞掉
    (idx=None) → `select_option` 返回 None → 权限面板在 TUI 里**永远弹不出来**,
    于是 Defect B 的 unaskable-allow 接手 → 静默放行。

修复位置:
  - core/multi_agent_v2/tools/permission_gate.py  ask/priv 分支: 危险时
    unaskable_policy="deny" (非危险保持 "allow", T2 免确认降级不动)
  - core/services/permission_service.py + cli/permission_service.py (双拷贝同步)
    request_permission: 识别 unaskable_policy="deny" → 无法询问即 DENY
  - cli/pt_app.py  pick_blocking/_open_pick: 接受 `searchable` 参 (透传 P0-2 意图),
    __init__ 初始化 _pick_searchable/_pick_search (老面板逐字等价, 红线③)
契约:
  - 危险操作 (破坏性 shell / local 出墙 / 敏感路径写 / 提权) 问不到人 = **拒绝**
  - 非危险操作问不到人 = 保持 "allow" 降级 (T2 便利语义不变)
  - TUI 面板路径不再因 searchable 参数缺失而 TypeError → 面板真能弹出供选择
"""
import asyncio
import importlib
import inspect

import pytest

from core.multi_agent_v2.tools.permission_gate import check_tool_permission
from core.services.clarification_service import get_clarification_service

BOTH_MODULES = ["core.services.permission_service", "cli.permission_service"]


def _unattended(monkeypatch):
    """清空到无人可问 (无回调 + 非 hold 策略): ask_permission 回 None。"""
    monkeypatch.delenv("PERMISSION_MODE", raising=False)
    monkeypatch.delenv("XIAOLEI_PERM_TIMEOUT_ACTION", raising=False)
    get_clarification_service().set_permission_ask_callback(None)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class TestGateDangerousUnaskableDenies:
    """gate 级危险地板: 「够到宿主 + 问不到人」必须拒绝; 沙盒隔离保持 allow。

    真机事故 (session 81aa5bc3, T2): local 出墙 `rm -rf` 静默执行 rc=0。
    本轮修复: gate 对「危险 且 够到宿主」(local 出墙 / 宿主敏感路径写) 传
    unaskable_policy='deny'。沙盒内破坏性命令有隔离保护 (HOME 镜像), 保持
    'allow' 无人值守可用 —— 不许被误杀 (见 test_regress_unattended_
    local_mode_confirm 沙盒契约 + AGENTS.md「隔离是默认, 出墙靠确认」)。
    """

    def test_local_destructive_shell_unaskable_denies(self, monkeypatch):
        """出墙(local)破坏性命令, 无回调 → 拒绝 (L564 无人值守 local→DENY)。"""
        _unattended(monkeypatch)
        res = _run(check_tool_permission(
            "execute_shell",
            {"command": "rm -rf ./xiaolei_local_probe", "mode": "local"},
            ctx=None))
        assert res.tier == "ask"
        assert res.allowed is False, "出墙(local)破坏性命令问不到人必须拒绝"
        assert (res.reason or res.message), "拒绝必须留痕 (reason/message 非空)"

    def test_local_destructive_shell_panel_failed_denies(self, monkeypatch):
        """面板打不开 (回调返回 None = 无有效应答) 的出墙破坏性命令 → 拒绝。

        这才是 unaskable_policy 修复真正的 red→green: 无此修复时 L564 被
        has_callback=True 跳过, 落到 unaskable→'allow' → 宿主 rm 静默执行。
        """
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        monkeypatch.delenv("XIAOLEI_PERM_TIMEOUT_ACTION", raising=False)
        cs = get_clarification_service()

        async def _cb_none(q):
            return None  # 面板异常/未应答 → 无有效答复 = unaskable

        monkeypatch.setattr(cs, "_permission_ask_callback", _cb_none)
        res = _run(check_tool_permission(
            "execute_shell",
            {"command": "rm -rf ./xiaolei_local_probe2", "mode": "local"},
            ctx=None))
        assert res.tier == "ask"
        assert res.allowed is False, "出墙 + 面板无有效应答 = 问不到人 → 危险地板拒绝"

    def test_sandbox_destructive_shell_unaskable_allows(self, monkeypatch):
        """控制项: 沙盒隔离罩住破坏性命令 → 保持 'allow' 无人值守可用 (不许误杀)。"""
        _unattended(monkeypatch)
        res = _run(check_tool_permission(
            "execute_shell",
            {"command": "rm -rf ./xiaolei_sandbox_probe"},  # 默认 mode=sandbox
            ctx=None))
        assert res.tier == "ask"
        assert res.allowed is True, "沙盒内破坏性命令有隔离保护, 问不到人保持 allow"

    def test_nondestructive_shell_unaskable_still_allows(self, monkeypatch):
        """控制项: 非危险 (make build) 问不到人保持 'allow' 降级 (T2 免确认)。"""
        _unattended(monkeypatch)
        res = _run(check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=None))
        assert res.tier == "ask"
        assert res.allowed is True, "非危险问不到人保持 allow 降级 (T2 免确认)"

    def test_sensitive_write_unaskable_denies(self, monkeypatch):
        """宿主敏感路径写 (无隔离) 问不到人 → 拒绝 (red→green: 旧代码 'allow'→放行)。"""
        _unattended(monkeypatch)
        res = _run(check_tool_permission(
            "write_file", {"path": "/etc/hostname", "content": "x"}, ctx=None))
        assert res.tier == "ask"
        assert res.allowed is False, "敏感宿主路径写 = 危险地板, 问不到人必须拒绝"


class TestServiceDenyPolicy:
    """service 级: request_permission 识别 unaskable_policy='deny' → 无法询问即 DENY
    (双拷贝 core + cli 同步)。"""

    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_deny_policy_denies_unaskable(self, modpath, monkeypatch):
        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType
        get_clarification_service().set_permission_ask_callback(None)
        svc = mod.PermissionService(mode="default")
        # READ_FILE 的 rule 是 require_confirmation=False: 'rule'/'allow' 回退本会 ALLOW,
        # 但 'deny' 必须压过它 (RED 前: 无 'deny' 分支 → 落 rule 回退 → True)
        assert await svc.request_permission(
            PT.READ_FILE, target="/tmp/x", unaskable_policy="deny") is False

    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_allow_policy_still_allows(self, modpath, monkeypatch):
        """控制项: 'allow' 降级语义保持 (非危险的 T2 免确认靠它)。"""
        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType
        get_clarification_service().set_permission_ask_callback(None)
        svc = mod.PermissionService(mode="default")
        assert await svc.request_permission(
            PT.READ_FILE, target="/tmp/x", unaskable_policy="allow") is True

    @pytest.mark.parametrize("modpath", BOTH_MODULES)
    async def test_real_answer_beats_policy(self, modpath, monkeypatch):
        """能问到时 unaskable_policy 不参与: 用户选 allow/deny 即生效 (面板正常路径)。"""
        mod = importlib.import_module(modpath)
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        PT = mod.PermissionType

        async def yes(q):
            return "allow"

        svc = mod.PermissionService(mode="default")
        get_clarification_service().set_permission_ask_callback(yes)
        assert await svc.request_permission(
            PT.READ_FILE, target="/tmp/y", unaskable_policy="deny") is True


class TestTuiPanelSignature:
    """Defect A: select_option/_tui_pick 传 `searchable=` 但 pick_blocking 无此参
    → TypeError 被吞 → 面板永不弹出。真 PTInputSession 必须接受该参。"""

    def test_pick_blocking_accepts_searchable_kwarg(self):
        from cli.pt_app import PTInputSession
        sig = inspect.signature(PTInputSession.pick_blocking)
        assert "searchable" in sig.parameters, \
            "select_option/curses_ui._tui_pick 传 searchable= 但 pick_blocking 无此参 " \
            "→ TypeError 被吞 → 权限面板在 TUI 里永远弹不出来 (危险地板被绕过)"

    def test_pick_blocking_call_shape_is_signature_compatible(self):
        """复现 select_option L195 的调用形状 `pick_blocking(title, items, 0, -1,
        searchable=…)`, 必须能被真签名接受 (不再 TypeError)。"""
        from cli.pt_app import PTInputSession
        sig = inspect.signature(PTInputSession.pick_blocking)
        # self + 4 个位置参 + searchable 关键字, 与 select_option/curses_ui 的调用一致
        bound = sig.bind(None, "t", ["a", "b"], 0, -1, searchable=True)
        bound.apply_defaults()
        assert bound.arguments.get("searchable") is True


class TestTuiPanelChain:
    """Defect A 链: pick_blocking 接受 searchable 后, select_option 的 TUI 分支
    返回真选中项 (不再恒 None)。"""

    def test_select_option_tui_returns_pick_not_none(self, monkeypatch):
        import cli.popups as popups
        from cli import tui_bridge, confirm_tier
        confirm_tier.set_tier(0)

        class FakeSess:
            def on_loop_thread(self):
                return False  # 让 maybe_offload 走内联, 避免 to_thread

            def pick_blocking(self, title, items, selected=0,
                              cancel_value=-1, searchable=False):
                return 0  # 默认选中第 0 项

        monkeypatch.setattr(tui_bridge, "active_session", lambda: FakeSess())
        opt = _run(popups.select_option(
            "权限请求", [{"label": "允许"}, {"label": "拒绝"}], header="权限请求"))
        confirm_tier.set_tier(0)
        assert opt is not None, "TUI 面板路径必须返回选中项, 不能恒 None"
        assert opt.label == "允许"
