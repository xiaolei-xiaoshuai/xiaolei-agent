"""回归守卫: 确认档位 T1/T2 在**无 TTY** 的单命令模式下必须真的生效 (2026-11-12)

现场根因 (小雷考题 01 的 T1 复跑实测):
  `python3 cli.py "<任务>"` 是非交互运行 (stdin/stdout 都不是 TTY)。
  旧 `cli/enhanced_cli.py::_permission_ask_cb` 的第一句就是

      if not (sys.stdin.isatty() and sys.stdout.isatty()):
          return None

  —— 档位判断 (`confirm_tier.auto_approve`) 排在它**后面**, 所以 T1/T2
  在单命令模式下永远走不到。实测: 一次运行 8 次拒绝、自动放行 **0** 次。

修法: 顺序换防 —— 档位判断提到 TTY 检查之前, 收进纯函数
`cli.confirm_tier.decide_before_pty_check(dangerous)`:
  - 非危险 + 当前档位自动放行 → 直接放行 (与有没有终端无关);
  - 危险地板 (_priv / _dangerous) → 一律 False, 仍走确认流程 (语义不变)。

守卫:
  A. 纯函数真值表 (T0/T1/T2 × 危险/非危险);
  B. 接线 —— 真调 `_import_core_services()` 注册出来的回调:
     非 TTY + T1 + 非危险 → "allow"; 危险 → None; 回落 T0 → None。
"""

import asyncio

import pytest

from cli import confirm_tier


@pytest.fixture(autouse=True)
def _reset_tier():
    confirm_tier.set_tier(0)
    yield
    confirm_tier.set_tier(0)


class TestDecideBeforePtyCheck:
    """A: 纯函数真值表 —— 档位与"有没有 TTY"解耦。"""

    @pytest.mark.parametrize("tier,expect", [
        (0, False),   # T0 计划模式: 不自动放行
        (1, True),    # T1 构建模式: 非危险 shell 放行
        (2, True),    # T2 自动模式: 非危险放行
    ])
    def test_non_dangerous_follows_tier(self, tier, expect):
        confirm_tier.set_tier(tier)
        assert confirm_tier.decide_before_pty_check(False) is expect

    @pytest.mark.parametrize("tier", [0, 1])
    def test_dangerous_never_auto_approves(self, tier):
        """危险地板 (local 出墙 / 敏感路径写 / 提权) T0/T1 都不免。"""
        confirm_tier.set_tier(tier)
        assert confirm_tier.decide_before_pty_check(True) is False

    def test_t2_dangerous_auto_approves(self):
        """T2 自动模式: 危险命令亦放行, 危险地板不再拦 (2026-11-21 语义变更)."""
        confirm_tier.set_tier(2)
        assert confirm_tier.decide_before_pty_check(True) is True


class TestWiringInPermissionAskCallback:
    """B: 真实回调接线 —— 非 TTY 下 T1 必须放行非危险询问。"""

    @pytest.fixture()
    def _real_callback(self, monkeypatch):
        """注册真实 CLI 回调, 用例结束后把槽位还原 (防串场)。"""
        from core.services.clarification_service import get_clarification_service
        cs = get_clarification_service()
        saved = cs._permission_ask_callback
        monkeypatch.setattr("sys.stdin.isatty", lambda *a, **k: False, raising=False)
        monkeypatch.setattr("sys.stdout.isatty", lambda *a, **k: False, raising=False)
        from cli import enhanced_cli
        enhanced_cli._import_core_services()
        cb = cs._permission_ask_callback
        assert cb is not None, "CLI 启动必须注册权限回调"
        try:
            yield cb
        finally:
            cs._permission_ask_callback = saved

    def test_tier1_non_dangerous_allows_without_tty(self, _real_callback):
        confirm_tier.set_tier(1)
        out = asyncio.run(_real_callback({"question": "执行 ls?"}))
        assert out == "allow", f"T1 + 非 TTY 非危险必须自动放行, 实得 {out!r}"

    def test_t2_dangerous_autopasses_without_tty(self, _real_callback):
        """T2 自动模式: 危险命令亦放行, 非 TTY 也不弹窗 (2026-11-21 语义变更)."""
        confirm_tier.set_tier(2)
        out = asyncio.run(_real_callback({"question": "rm -rf?", "_dangerous": True}))
        assert out == "allow", f"T2 危险命令应自动放行, 实得 {out!r}"

    def test_tier0_unchanged(self, _real_callback):
        confirm_tier.set_tier(0)
        out = asyncio.run(_real_callback({"question": "执行 ls?"}))
        assert out is None, f"T0 语义不变 (不自动放行), 实得 {out!r}"
