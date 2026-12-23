r"""P0-3 (2026-11-10) 漏改守卫: 权限弹窗拿 PickedOption 跟字符串做 == 比对.

事故根因:
  select_option 在 P0-3 把回传从「label 字符串」升级成 PickedOption 对象。
  P0-3 的兼容契约 (红线③) 只保住了 **拼串** 场景 (f"…{sel}" → __str__ → label),
  没保住 **等值比较** 的调用点:
    - cli/popups.py confirm_permission:  `if lbl == picked:` (str == PickedOption)
      恒 False → 循环走完 return None = 「无法询问」→
        · 危险 mode=local (dangerous+出墙): unaskable_policy=deny → 用户点「允许」
          也被误判拒, 日志记「用户拒绝了 execute_shell」(2026-11-12 小雷考题现场)。
        · 非危险命令: unaskable_policy=allow → 用户点「拒绝」被静默放行 (倒置, 更糟)。
    - cli/handlers/chat_handler.py 裸 /orchestrate: `re.match(r"^(\d+)", sel)`
      sel 是 PickedOption → TypeError: expected string or bytes-like object。

守卫口径:
  归一一律走 P0-3 红线③契约 str(picked)==label (PickedOption / 老 str 返回都安全)。
"""
import re
import sys
import asyncio
from unittest import mock

import pytest

from core.multi_agent_v2.agents.clarification_options import PickedOption


# ── confirm_permission: PickedOption 回传必须正确归一成 token ──────────────


def _run_confirm_permission(monkeypatch, selected, password=None,
                           password_required=False):
    """fake select_option 回 `selected`, 驱动真实 confirm_permission, 返回 token。"""
    import cli.popups as popups

    async def fake_select_option(question, options, *, header="", **kw):
        return selected
    monkeypatch.setattr(popups, "select_option", fake_select_option)
    if password is not None:
        async def fake_pw():
            return password
        monkeypatch.setattr(popups, "_prompt_password_input", fake_pw)
    # 测试环境 stdin/stdout 非 TTY → 过 confirm_permission 的 TTY 门
    with mock.patch.object(sys.stdin, "isatty", return_value=True), \
         mock.patch.object(sys.stdout, "isatty", return_value=True):
        return asyncio.run(popups.confirm_permission(
            "执行 rm -rf x", password_required=password_required))


def test_confirm_allow_pickedoption(monkeypatch):
    """PickedOption(允许) → "allow" (P0-3 前旧行为, 升级后不得丢)。"""
    sel = PickedOption(label="允许", description="仅本次执行",
                       action="accepted")
    assert _run_confirm_permission(monkeypatch, sel) == "allow"


def test_confirm_allow_session_pickedoption(monkeypatch):
    """PickedOption(本次会话允许) → "allow_session"。"""
    sel = PickedOption(label="本次会话允许",
                       description="同类操作本会话不再问", action="accepted")
    assert _run_confirm_permission(monkeypatch, sel) == "allow_session"


def test_confirm_deny_pickedoption(monkeypatch):
    """PickedOption(拒绝) → "deny"。

    这是「倒置侧」的守卫: 旧 bug 下拒绝会掉进 None (无法询问),
    非危险命令 unaskable_policy=allow → 用户点拒绝仍被静默放行。
    必须返回 "deny" 而非 None。
    """
    sel = PickedOption(label="拒绝", description="不执行, 零副作用",
                       action="accepted")
    assert _run_confirm_permission(monkeypatch, sel) == "deny"


def test_confirm_password_pickedoption(monkeypatch):
    """PickedOption(授权+输入密码) + password → (token, password) 元组。"""
    sel = PickedOption(label="授权 + 输入密码",
                       description="提权命令", action="accepted")
    out = _run_confirm_permission(monkeypatch, sel, password="hunter2",
                                  password_required=True)
    assert out == ("allow_with_password", "hunter2")


def test_confirm_cancel_none(monkeypatch):
    """取消/EOF (select_option 回 None) → confirm_permission 回 None (无法询问)。"""
    assert _run_confirm_permission(monkeypatch, None) is None


# ── 向后兼容: 老字符串回传 (测试 fake / P0-3 前) 仍工作 ──────────────────


def test_confirm_str_backward_compat(monkeypatch):
    """select_option 直接回 label 字符串 (P0-3 前语义) → 照旧归一。"""
    assert _run_confirm_permission(monkeypatch, "允许") == "allow"
    assert _run_confirm_permission(monkeypatch, "拒绝") == "deny"
    assert _run_confirm_permission(monkeypatch, "本次会话允许") == "allow_session"


# ── chat_handler 裸 /orchestrate: re.match 不得再吃 PickedOption ─────────


def test_orchestrate_rematch_survives_pickedoption():
    r"""归一红线: str(PickedOption)==label, re.match 作用在 label 上不再 TypeError.

    旧写法 re.match(r"^(\d+)", sel) (sel=PickedOption) 直接抛
    TypeError: expected string or bytes-like object。修复后走 str(sel)。
    """
    sel = PickedOption(label="3. 分治", description="d", action="accepted")
    # 旧写法实锤会崩 (回归演示, 锁住根因形状)
    with pytest.raises(TypeError):
        re.match(r"^(\d+)", sel)
    # 修复后的归一: 从 label 提编号
    m = re.match(r"^(\d+)", str(sel)) if sel else None
    assert m is not None and m.group(1) == "3"
    # 老 str 回传同路径
    m2 = re.match(r"^(\d+)", str("1. 串行")) if "1. 串行" else None
    assert m2 is not None and m2.group(1) == "1"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
