"""回归守卫：模式切换档位↔标记位同步 (2026-12-02)。

用户现场：
1. 规划模式选「执行」后，档位切了 T1 但底栏仍显示规划模式；
2. Shift+Tab 切到调试/自动后，底栏仍显示规划模式；
3. 下一轮任务仍被误判成规划模式（plan_mode_active 残留 True）。

根因：confirm_tier 档位与 command_parser.plan_mode 标记位多处不同步。

修复：
- confirm_tier 加档位变更同步回调（core 不反向 import cli）
- CLI 启动时注册回调：set_tier/cycle 切档后自动把 plan_mode 对齐到档位
- plan_gate 执行分支：档位非 T0（/plan 独立开的规划）时显式同步清标记位

本守卫锁住上述同步链路，不依赖真实 TUI/弹窗。
"""
from __future__ import annotations

import pytest

from core.services import confirm_tier as ct


@pytest.fixture(autouse=True)
def _restore_tier():
    """每个测试后恢复档位 T0 + 标记位，避免测试间污染。"""
    orig = ct.get_tier()
    yield
    ct.set_tier(orig)


def _parser():
    """导入 CLI parser（触发同步回调注册），返回全局实例。"""
    from cli.command_parser import get_command_parser
    return get_command_parser()


def test_set_tier_clears_plan_flag():
    """set_tier(1)/(2) 自动把 parser.plan_mode 清成 False。"""
    p = _parser()
    ct.set_tier(0)
    p.plan_mode = True
    assert p.plan_mode_active is True

    ct.set_tier(1)
    assert p.plan_mode is False, "set_tier(1) 后标记位应清"
    assert p.plan_mode_active is False
    assert ct.tier_label() == "调试模式"

    ct.set_tier(2)
    assert p.plan_mode is False
    assert ct.tier_label() == "自动模式"


def test_set_tier_t0_sets_plan_flag():
    """切回 T0 时标记位应 True（规划模式）。"""
    p = _parser()
    ct.set_tier(2)
    assert p.plan_mode is False
    ct.set_tier(0)
    assert p.plan_mode is True, "T0 时标记位应 True"
    assert p.plan_mode_active is True


def test_cycle_syncs_flag_each_step():
    """Shift+Tab 循环每步都同步：T0→T1→T2→T0。"""
    p = _parser()
    ct.set_tier(0)
    assert (ct.get_tier(), p.plan_mode) == (0, True)

    ct.cycle()
    assert (ct.get_tier(), p.plan_mode) == (1, False)
    ct.cycle()
    assert (ct.get_tier(), p.plan_mode) == (2, False)
    ct.cycle()
    assert (ct.get_tier(), p.plan_mode) == (0, True)


def test_mode_display_follows_tier():
    """底栏 _mode() 应跟随档位显示（切档后不再残留「规划模式」）。"""
    p = _parser()
    from cli.tui_chrome import ChromeCollector

    # 造一个最小 cli stub 供 _mode() 读取
    class FakeCli:
        command_parser = p
        chat_mode = False

    collector = object.__new__(ChromeCollector)
    collector._cli = FakeCli()

    ct.set_tier(0)
    assert collector._mode() == "规划模式"
    ct.set_tier(1)
    assert collector._mode() == "调试模式", "切 T1 后底栏应显示调试模式"
    ct.set_tier(2)
    assert collector._mode() == "自动模式"


def test_plan_gate_execute_syncs_flag_when_tier_not_zero(monkeypatch):
    """/plan 独立开规划（档位 T1 + plan_mode=True）选执行 → 标记位应清。"""
    p = _parser()
    ct.set_tier(1)          # 档位调试，但用户 /plan 开了规划
    p.plan_mode = True
    assert p.plan_mode_active is True

    # 直接调 plan_gate 的执行分支逻辑（不弹窗）：档位非 T0 时显式 sync
    ct.sync_parser_state(p)
    assert p.plan_mode is False, "执行后标记位应清，下一轮不再走规划"
    assert ct.get_tier() == 1, "档位不应被改（仍是调试）"


def test_register_sync_callback_exposed():
    """薄壳 cli.confirm_tier 暴露 register_sync_callback。"""
    from cli import confirm_tier as cli_ct
    assert hasattr(cli_ct, "register_sync_callback")
