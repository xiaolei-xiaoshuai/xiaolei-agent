"""回归守卫: sudo 提权降问 — ShellGuard 不再一刀切 high 拦截纯提权命令
(2026-11-10, 现场: 小雷考题 6 道终端题 01~06 全失败, 根因链见下)

根因一句话:
  shell_guard.py 把 "sudo " 无条件打成 high → ShellGuard 在 middlewares.py
  里跑在 permission_gate priv 分叉**之前** (shell_guard.scan 先, 再 check_tool_permission),
  把所有含 sudo 的命令直接拦死。permission_gate 已把 sudo 设计成 "提权降问"
  (有人在场→弹授权+输密码; 无人值守→拒绝指路), 但永远走不到那一步。
  小雷 Agent 于是只能反复硬试 sudo 或被 "已拦截" 挡住, 01 题的 "建 /app 需 sudo"
  死锁, 6 道题全崩。

修复位置:
  - core/multi_agent_v2/tools/shell_guard.py
    DANGEROUS_PATTERNS: sudo/su 从 high → medium (放行附警告, 让命令流到
    permission_gate priv 分叉); 新增 "sudo+破坏性目标" high 红线
    (rm/chmod/chown/mkfs/dd/shutdown/reboot/init) 保证提权放大破坏面仍被拦。

契约 (守卫断言):
  ① 纯提权 (sudo ls / sudo mkdir / sudo pip) → 无 high 风险, 不被 ShellGuard 拦
     (medium 警告保留, 语义 "提权降问" 交给 permission_gate 处理)
  ② 提权 + 破坏性 (sudo rm -rf / / sudo chmod 777 / sudo mkfs) → 仍有 high, 红线不放宽
  ③ get_safe_command 对 sudo 的剥离行为不变 (降级后兜底逻辑不受影响)
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools.shell_guard import ShellGuard, DANGEROUS_PATTERNS


class TestPureSudoNotHigh:
    """① 纯提权命令 (无破坏性目标) 不再被 ShellGuard 打 high → 可流到 priv 分叉"""

    def test_sudo_ls_medium_only(self):
        g = ShellGuard()
        r = g.scan("sudo ls /root")
        # 不再有任何 high 风险项
        assert not any(x.level == "high" for x in r.risks), \
            f"纯提权不应再有 high 风险 (会拦死 priv 分叉): {[(x.level, x.description) for x in r.risks]}"
        # medium 提权警告保留 (语义提示, 不拦截)
        assert any(x.level == "medium" and "提权" in x.description for x in r.risks), \
            "medium 提权警告应保留"

    def test_sudo_mkdir_not_blocked_by_high(self):
        """现场命令: 小雷考题 00_环境准备.sh 的 sudo mkdir -p /app。"""
        g = ShellGuard()
        r = g.scan("sudo mkdir -p /app")
        # mkdir -p /app 不含破坏性目标 → 无 high; 该命令应放行到 priv 分叉
        high = [x for x in r.risks if x.level == "high"]
        assert not high, f"sudo mkdir -p /app 不应被 ShellGuard high 拦死: {high}"

    def test_sudo_pip_not_high(self):
        g = ShellGuard()
        r = g.scan("sudo pip install word2number")
        assert not any(x.level == "high" for x in r.risks), \
            f"sudo pip install 是合法提权安装, 不应 high: {[(x.level, x.description) for x in r.risks]}"

    def test_su_dash_root_medium_only(self):
        g = ShellGuard()
        r = g.scan("su - root")
        # su - 本身降 medium; 无破坏性目标组合 → 不再 high
        assert not any(x.level == "high" and "切换用户" in x.description for x in r.risks), \
            f"纯 su - 不应再有 high 切换用户风险"


class TestPrivEscalationStillHigh:
    """② 提权 + 破坏性目标: 红线不放宽 (提权放大破坏面仍 high 拦)"""

    def test_sudo_rm_rf_root_high(self):
        g = ShellGuard()
        r = g.scan("sudo rm -rf /")
        assert any(x.level == "high" for x in r.risks), "sudo rm -rf / 必须仍 high"

    def test_sudo_chmod_777_high(self):
        g = ShellGuard()
        r = g.scan("sudo chmod 777 /etc/passwd")
        # chmod 777 自身 high (DANGEROUS_PATTERNS) + sudo 破坏性组合 high
        assert any(x.level == "high" for x in r.risks), "sudo chmod 777 必须仍 high"

    def test_sudo_mkfs_high(self):
        g = ShellGuard()
        r = g.scan("sudo mkfs.ext4 /dev/sda1")
        assert any(x.level == "high" for x in r.risks), "sudo mkfs 必须仍 high"

    def test_sudo_shutdown_high(self):
        g = ShellGuard()
        r = g.scan("sudo shutdown -h now")
        assert any(x.level == "high" for x in r.risks), "sudo shutdown 必须仍 high"


class TestSafeCommandFallbackUnchanged:
    """③ get_safe_command 对 sudo 的剥离兜底不受降级影响"""

    def test_still_strips_sudo(self):
        g = ShellGuard()
        out = g.get_safe_command("sudo pip install x")
        assert "sudo" not in out
        assert "pip install x" in out


class TestPatternTableUpdated:
    """DANGEROUS_PATTERNS 表本身: sudo/su 不再是 high 行"""

    def test_sudo_pattern_is_medium(self):
        for pat, desc, level in DANGEROUS_PATTERNS:
            if desc == "使用 sudo 提权":
                assert level == "medium", "sudo 提权已从 high 降为 medium (提权降问)"
                break
        else:
            raise AssertionError("找不到 '使用 sudo 提权' 模式行")

    def test_sudo_destructive_high_exists(self):
        """提权+破坏性目标 的 high 红线必须存在 (防误降级)。"""
        descs = [d for _, d, _ in DANGEROUS_PATTERNS]
        assert any("破坏性" in d for d in descs), \
            "必须存在 'sudo+破坏性' high 红线模式"
