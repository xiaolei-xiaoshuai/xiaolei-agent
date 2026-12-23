"""回归守卫: shell_guard 「递归删除根目录」只拦根本身, 不再误杀用户数据子路径。

2026-11-13 考题现场 (Q05 tree-directory-parser): agent 执行合法的数据清理
`rm -rf /Users/Admin/xiaolei_exam_app/files_dir`（素材准备脚本同款操作）被
DANGEROUS_PATTERNS 旧正则 `rm\\s+-rf\\s+/`（无目标边界）判成高危"递归删除根目录",
安全扫描失败, 整条解题链路被堵死, 题目 05 交不出。

语义变更: 根删除模式加前瞻边界 `_RMRF_ROOT_BOUND` — `/` 后须是
行尾/空白/命令分隔符(& ; |)/换行/`/`(即 //)/`*`(即 /*);
`/<dirname>/...` 子路径放行, 交给权限档位 (T2 红档) 裁决。

配套迁移: tests/test_shell_guard_bounds.py 的 `rm -rf /tmp/x` 从高危组移到合法组
(见其注释), 本文件是根因守卫。
"""
import pytest

from core.multi_agent_v2.tools.shell_guard import ShellGuard


@pytest.fixture()
def guard():
    return ShellGuard()


class TestUserSubpathAllowed:
    """用户数据目录的递归清理 = 合法, 不许再判高危。"""

    @pytest.mark.parametrize("cmd", [
        "rm -rf /Users/Admin/xiaolei_exam_app/files_dir",
        "rm -rf /Users/Admin/xiaolei_exam_app",
        "rm -rf /tmp/x",
        "rm -rf /tmp",
        # 注: `rm -rf a && rm -rf b` 仍被 injection 层"命令拼接递归删除"判高危
        # (test_shell_guard_bounds.py TestInjectionDetection 既有设计), 不属本守卫范围。
    ])
    def test_user_subpath_not_high(self, guard, cmd):
        r = guard.scan(cmd)
        assert r.safe, f"用户子路径被误杀: {cmd!r} risks={[(x.description, x.level) for x in r.risks]}"


class TestRootItselfStillHigh:
    """根本身 (/ // /* 及 flag 分离/反序变体) 必须仍拦。"""

    @pytest.mark.parametrize("cmd", [
        "rm -rf /",
        "rm -fr /",
        "rm -r -f /",
        "rm -f -r /",
        "rm -R /",
        "rm -rf //",
        "rm -rf /*",
        "sudo rm -rf /",
        "rm -rf /; echo x",
    ])
    def test_root_still_high(self, guard, cmd):
        r = guard.scan(cmd)
        assert not r.safe, f"根删除必须仍高危: {cmd!r}"
        assert any(x.level == "high" for x in r.risks)


class TestSystemDirsSelfStillHigh:
    """系统目录自身 (L45-47 边界式) 不受本次改动影响。"""

    @pytest.mark.parametrize("cmd", [
        "rm -rf /etc",
        "rm -rf /usr",
        "rm -rf /home",
    ])
    def test_system_dir_self_high(self, guard, cmd):
        r = guard.scan(cmd)
        assert not r.safe and any(x.level == "high" for x in r.risks), f"{cmd!r} 应仍高危"
