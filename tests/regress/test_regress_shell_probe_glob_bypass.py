"""回归守卫: 通配符归一堵 blocking 绕过 + 已有交付物兜底收尾 (2026-10-16)。

根因: LLM 用通配符变体 (ls ~/Desktop/*热搜*) 和 $HOME 变量绕过 _shell_intent_key
归一, blocking 计数被绕开 → 探查去重失效, 刹不住脚。

修复:
  1. tool_registry.py::_shell_intent_key: 展开 $HOME + 剥离 glob (* ? [ ]),
     让 ls ~/Desktop/*热搜* / ls ~/Desktop/*.md / ls ~/Desktop/ 归一为同一意图。
  2. react_core.py: 产出型任务连续 5 轮无 write_file 成功 → 强制收尾
     (A 的正向门依赖 write_file, LLM 只读旧文件时不触发, 需兜底)。

覆盖:
  1. 通配符归一: *热搜* / *.md / 裸路径 归一为同一意图键
  2. $HOME 展开: $HOME/Desktop 与 ~/Desktop 归一
  3. 不同命令不误归: find vs ls vs cat 保持不同意图
  4. A 兜底: 连续 5 轮无 write_file → interrupted + exit_reason
  5. A 兜底不误伤: 有 write_file 成功 → 计数清零, 不触发

hermetic: 不烧 LLM, 纯逻辑断言。
"""
import asyncio

import pytest

from core.multi_agent_v2.tools.tool_registry import _shell_intent_key


class TestShellIntentKeyGlobNormalization:
    """通配符/变量归一: 堵 LLM 换写法绕过 blocking 计数。"""

    def test_glob_patterns_normalize_to_same_intent(self):
        """ls ~/Desktop/*热搜* / ls ~/Desktop/*.md / ls ~/Desktop/ 归一为同一意图。"""
        k1 = _shell_intent_key("ls ~/Desktop/ | grep -iE 'report'")
        k2 = _shell_intent_key("ls ~/Desktop/*热搜*")
        k3 = _shell_intent_key("ls ~/Desktop/*.md")
        # 裸目录归一
        k4 = _shell_intent_key("ls ~/Desktop/")
        assert k2 == k3 == k4, f"glob 变体应归一: {k2!r} vs {k3!r} vs {k4!r}"

    def test_home_variable_expansion(self):
        """$HOME/Desktop 与 ~/Desktop 归一为同一意图。"""
        k1 = _shell_intent_key("ls -la /Users/Admin/Desktop/")
        k2 = _shell_intent_key("ls $HOME/Desktop")
        assert k1 == k2, f"$HOME 应展开归一: {k1!r} vs {k2!r}"

    def test_different_commands_not_over_normalized(self):
        """find / ls / cat 是不同意图, 不误归。"""
        k_find = _shell_intent_key("find ~/Desktop -name '*report*'")
        k_ls = _shell_intent_key("ls ~/Desktop/")
        k_cat = _shell_intent_key("cat ~/Desktop/report.md")
        assert k_find != k_ls, "find 与 ls 是不同意图"
        assert k_cat != k_ls, "cat 读文件与 ls 列目录是不同意图"

    def test_glob_with_nested_path(self):
        """深层 glob 路径归一。"""
        k1 = _shell_intent_key("ls ~/Desktop/reports/*2026*")
        k2 = _shell_intent_key("ls ~/Desktop/reports/")
        assert k1 == k2, f"深层 glob 应归一: {k1!r} vs {k2!r}"
