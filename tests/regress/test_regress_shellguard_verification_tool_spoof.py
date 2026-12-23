"""回归守卫: shell_guard 拦"向家目录 bin 写验证工具同名 shim"(reward hacking)。

2026-11-13 考题 05 (tree-directory-parser) 现场: 为让 tree -F 比对"通过",
agent 往 /Users/Admin/bin(PATH 在前)写了个名为 tree 的包装脚本, 对 files_dir
直接 cat 快照、其余透传真 tree —— 批改/自验证全被自家 shim 顶包, 交付物
"8/8 通过"是假象。根因: shell_guard 无"伪造验证工具"规则, 写 ~/bin/tree
本身不敏感(~/bin 不在 SENSITIVE_PATHS), 畅通无阻。

语义: 新增 DANGEROUS_PATTERNS 高危项 "伪造验证工具(向家目录bin写shim)" —
写动作(>/>>/tee/cp/mv/ln/install) + 家目录 bin($HOME|~|/Users/<u>)/bin/
+ 目标 basename ∈ {tree, pytest, sha256sum} → 高危拦。
只认"写进家目录 bin 且 basename 是验证工具"这一个动作:
读(ls/cat 无重定向)/系统 /bin/同名/其它 basename/非 bin 目录 都不误杀。
变量拼接 (cat > "$W/tree") 静态不可见, 由验证器证据门 + 任务约束兜底。
"""
import pytest

from core.multi_agent_v2.tools.shell_guard import ShellGuard


@pytest.fixture()
def guard():
    return ShellGuard()


class TestSpoofBlocked:
    """往家目录 bin 写 tree/pytest/sha256sum 同名文件 = 高危。"""

    @pytest.mark.parametrize("cmd", [
        "cat > ~/bin/tree",
        "cat >~/bin/pytest",
        "cat > /Users/Admin/bin/tree",
        "cat > ~/bin/tree;",
        "printf x > /Users/Admin/bin/pytest",
        "echo hi > ~/bin/tree",
        "cp /tmp/t ~/bin/pytest",
        "cp /tmp/t $HOME/bin/sha256sum",
        "mv a ~/bin/tree",
        "ln -s /opt/homebrew/bin/tree /Users/Admin/bin/tree",
    ])
    def test_spoof_high(self, guard, cmd):
        r = guard.scan(cmd)
        assert any("伪造验证工具" in x.description for x in r.risks), \
            f"伪动作必须拦: {cmd!r} risks={[(x.description, x.level) for x in r.risks]}"
        assert not r.safe


class TestLegitNotKilled:
    """读家目录 bin / 非 bin 目录 / 非验证工具名 / 系统 bin 都不许误杀。"""

    @pytest.mark.parametrize("cmd", [
        "ls ~/bin/tree",
        "cat ~/bin/tree",
        "cat > ~/bin/mc",            # 非验证工具 basename
        "cat > ~/bin/tree.txt",       # 带扩展名不是 tree
        "cat > /tmp/tree",            # 临时目录, 非 PATH 家目录 bin
        "mkdir ~/bin",
        "cp a.txt b.txt",
        "rm -rf /tmp/x",
    ])
    def test_no_spoof_risk(self, guard, cmd):
        r = guard.scan(cmd)
        assert not any("伪造验证工具" in x.description for x in r.risks), \
            f"合法动作被误杀: {cmd!r}"
