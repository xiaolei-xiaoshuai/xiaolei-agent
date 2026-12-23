"""回归守卫: 确认档位状态机 + 危险地板原语 (2026-11-10 确认档位与弹窗化 Step ①)

根因/理由: 用户"按确认按到烦" → 对标 Claude Code Shift+Tab 三档确认强度。
档位**仅会话内有效** (纯内存), 但危险地板 (sudo/rm -rf/敏感路径/local 出墙)
任何档位都不绕过。Step ① 是纯加法: T0 (默认) 行为零变化。
修复位置:
  - cli/confirm_tier.py (新模块: 状态机 + 真值表纯函数)
  - core/multi_agent_v2/tools/permission_gate.py
    is_destructive_command / is_sensitive_write_path / dangerous_hint_for
契约:
  - should_auto_approve 真值表 (T0 恒 False; T1 仅非危险 shell 放行; T2 全放行, 含危险命令)
  - 危险标记 (is_destructive_command / is_sensitive_write_path) 是"危险地板"，T0/T1 都弹，T2 自动模式下放行
  - apply_launch 优先级: 显式参数 > env XIAOLEI_CONFIRM_TIER > 0; 非法回落 0
"""
import pytest

from cli import confirm_tier
from core.multi_agent_v2.tools.permission_gate import (
    dangerous_hint_for,
    is_destructive_command,
    is_sensitive_write_path,
)


@pytest.fixture(autouse=True)
def _reset_tier():
    """档位是进程级单例 —— 用例间互不串场, 每个用例前复位 T0。"""
    confirm_tier.set_tier(0)
    yield
    confirm_tier.set_tier(0)


class TestTruthTable:
    """should_auto_approve 全 8 行真值表 (纯函数, 直接打表)。"""

    @pytest.mark.parametrize("tier,kind,dangerous,expect", [
        (0, confirm_tier.KIND_SHELL_GATE, False, False),
        (0, confirm_tier.KIND_SHELL_GATE, True, False),
        (0, confirm_tier.KIND_UI_CONFIRM, False, False),
        (1, confirm_tier.KIND_SHELL_GATE, False, True),
        (1, confirm_tier.KIND_SHELL_GATE, True, False),   # 危险地板
        (1, confirm_tier.KIND_UI_CONFIRM, False, False),
        (2, confirm_tier.KIND_SHELL_GATE, False, True),
        (2, confirm_tier.KIND_SHELL_GATE, True, True),    # T2 自动模式: 危险命令亦放行
        (2, confirm_tier.KIND_UI_CONFIRM, False, True),
    ])
    def test_table(self, tier, kind, dangerous, expect):
        assert confirm_tier.should_auto_approve(tier, kind, dangerous) is expect


class TestCycleParseLabel:
    def test_cycle_wraps(self):
        assert confirm_tier.get_tier() == 0
        assert confirm_tier.cycle() == 1
        assert confirm_tier.cycle() == 2
        assert confirm_tier.cycle() == 0

    @pytest.mark.parametrize("raw", ["0", "1", "2", "strict", "lite", "auto"])
    def test_parse_valid(self, raw):
        assert confirm_tier.parse_tier_arg(raw) in (0, 1, 2)

    @pytest.mark.parametrize("raw", ["3", "5", "banana", "", "  ", None, "00", "strictest"])
    def test_parse_invalid(self, raw):
        assert confirm_tier.parse_tier_arg(raw) is None

    @pytest.mark.parametrize("tier,label", [
        (0, "规划模式"),
        (1, "调试模式"),
        (2, "自动模式"),
    ])
    def test_label_visibility(self, tier, label):
        """2026-11-11 语义迁移 (原断言: T0 空串裁掉 / T1·T2 非空):
        展示改模式式后三档全非空, 底栏常显当前模式 (用户现场: 切模式不刷
        日志区, 底栏是唯一展示面, T0 裁掉就无反馈)。"""
        confirm_tier.set_tier(tier)
        assert confirm_tier.tier_label() == label
        confirm_tier.set_tier(0)

    def test_set_tier_rejects_junk(self):
        assert confirm_tier.set_tier("not-a-tier") is False
        assert confirm_tier.get_tier() == 0  # no-op 不污染当前档


class TestApplyLaunch:
    def test_arg_beats_env(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_CONFIRM_TIER", "0")
        assert confirm_tier.apply_launch("2") == 2

    def test_env_fallback(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_CONFIRM_TIER", "1")
        assert confirm_tier.apply_launch(None) == 1

    def test_nothing_defaults_zero(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_CONFIRM_TIER", raising=False)
        assert confirm_tier.apply_launch(None) == 0

    def test_invalid_arg_falls_to_env_then_zero(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_CONFIRM_TIER", raising=False)
        assert confirm_tier.apply_launch("9") == 0


class TestDestructiveCommand:
    @pytest.mark.parametrize("cmd", [
        "rm -rf /", "rm -rf ~/x", "find . -delete", "find . -exec rm -rf {} ;",
        "echo a > /etc/x", "chmod -R 777 /", "mv /a /b", "dd if=/dev/zero of=/dev/sda",
        "shutdown now",
    ])
    def test_marked_dangerous(self, cmd):
        assert is_destructive_command(cmd) is True, cmd

    @pytest.mark.parametrize("cmd", [
        "ls -la", "make test", "cat /etc/hosts", "git status", "echo hello",
    ])
    def test_not_marked(self, cmd):
        assert is_destructive_command(cmd) is False, cmd


class TestSensitiveWritePath:
    def test_etc_sensitive(self):
        assert is_sensitive_write_path("/etc/passwd") is True

    def test_ssh_sensitive(self):
        assert is_sensitive_write_path("~/.ssh/authorized_keys") is True

    def test_longer_same_name_not_misjudged(self):
        # 前缀匹配带 "/" 边界 —— "/etcx" 不是 "/etc" 下的文件。
        assert is_sensitive_write_path("/etcx/passwd") is False

    def test_normal_home_path_not_sensitive(self):
        assert is_sensitive_write_path("~/Documents/notes.md") is False


class TestDangerousHintFor:
    def test_destructive_shell(self):
        args = {"command": "rm -rf /tmp/x"}
        assert dangerous_hint_for("execute_shell", args) is True

    def test_local_mode_shell(self):
        args = {"command": "ls -la", "mode": "local"}
        assert dangerous_hint_for("execute_shell", args) is True

    def test_sandbox_nondestructive_shell_not_dangerous(self):
        args = {"command": "make test", "mode": "sandbox"}
        assert dangerous_hint_for("execute_shell", args) is False

    def test_sensitive_write(self):
        args = {"path": "/etc/hostname"}
        assert dangerous_hint_for("write_file", args) is True

    def test_normal_write_not_dangerous(self):
        args = {"path": "~/project/out.md"}
        assert dangerous_hint_for("write_file", args) is False

    def test_unrelated_tool_not_dangerous(self):
        assert dangerous_hint_for("fetch_url", {"url": "https://x"}) is False
