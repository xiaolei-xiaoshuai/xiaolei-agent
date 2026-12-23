"""2026-10-13 | fleet_live _frame_budget 用了 TerminalSize.rows (不存在的属性) →
AttributeError 被 except 吞掉, 静默降级 budget=4 → 所有终端的覆盖层帧被截成 4 行,
尾部追加的"主屏流水"面板/追加行永远出不了帧 (冒烟断言 ① 假失败)。
修复位置: cli/fleet_live.py::_frame_budget — 改用 .lines。

本守卫: 注入定值 terminal_size 钉死 .lines 读取路径 (回归 .rows 会落 except → 4),
另钉死 except 兜底 4 的既有语义 (不改变降级行为)。"""
import os
import types

import cli.fleet_live as fl


def test_frame_budget_reads_lines_not_rows(monkeypatch):
    # TerminalSize 是 tuple 子类 — 构造只收一个可迭代参数 (shutil 源码同款
    # `os.terminal_size((columns, lines))`), 两个 int 位置参会 TypeError
    fake = types.SimpleNamespace(
        get_terminal_size=lambda fallback: os.terminal_size((80, 24)))
    monkeypatch.setattr(fl, "shutil", fake)
    assert fl._frame_budget() == 22, "24 行终端预算 = 24-2 (回归 .rows 会走 except → 4)"
    # 短终端仍钉在最小 4
    fake_short = types.SimpleNamespace(
        get_terminal_size=lambda fallback: os.terminal_size((80, 6)))
    monkeypatch.setattr(fl, "shutil", fake_short)
    assert fl._frame_budget() == 4


def test_frame_budget_exception_fallback_is_four(monkeypatch):
    def _boom(fallback):
        raise OSError("no tty")

    monkeypatch.setattr(fl, "shutil", types.SimpleNamespace(
        get_terminal_size=_boom))
    assert fl._frame_budget() == 4, "取尺寸失败静默降级 4 (既有语义, 不炸主流程)"
