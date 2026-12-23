"""刀 4 (2026-10-11, 对齐 OpenCode glob.go/grep.go searchPath 兜底 + bash.go CWD 锚定)
探查类工具引用不存在路径 → 回显真实仓库根 hint 回归守卫。

根因: LLM 路径幻觉 (把仓库根写成 ~/小雷版agent 查空) → 工具查空没告诉它真实根在哪
→ LLM 傻掉换 ~ 前缀再试 / 跳去 search_history 绕 (10-11 实跑 agents 目录分析卡死链路)。
OpenCode 治本: glob.go:102 / grep.go:142 searchPath 兜底 WorkingDirectory;
bash.go:287 持久 shell CWD 锚定仓库根。

修法 (本 commit):
  - _handle_glob_search:  search_path 不存在且非 cwd → 返回里补 "⚠️ 路径不存在 + 当前仓库根是 X" hint
  - _handle_grep_search:  同上 (grep 搜索路径不存在时同样回显真实根)
  - _handle_execute_shell: 探查类命令 (find/ls/grep/rg/wc) 引用不存在路径 → 结果附 hint;
    写操作 (rm/mv/cp) 不在此列, 仍走 ShellGuard 拦截 (安全边界不变)。

守卫点:
  1. glob: 不存在的 search_path 返回含 "路径不存在" + 真实 cwd
  2. grep:  同上
  3. execute_shell: find 引用不存在路径, 结果含 "路径不存在" hint
  4. execute_shell: 正常路径不触发 hint (不误伤)
"""
import asyncio
import os

from core.multi_agent_v2.tools import tool_registry


def _data(result) -> str:
    """glob/grep 经 tool_result.ok() 返回 {'ok':True,'data':text} — 取 data。
    execute_shell 返回 {'result':{'content':[{'text':...}]}} — 走 _shell_text。"""
    if isinstance(result, dict) and "data" in result:
        return str(result.get("data", ""))
    return str(result.get("result", ""))


def _shell_text(result) -> str:
    _r = result.get("result", {})
    if isinstance(_r, dict):
        _content = _r.get("content", [])
        return " ".join(str(c.get("text", "")) for c in _content) if isinstance(_content, list) else str(_content)
    return str(_r)


class TestGlobPathHallucCorrection:
    def test_glob_missing_path_returns_root_hint(self):
        """glob 搜索不存在路径 → 返回含 '路径不存在' + 当前仓库根。"""
        result = asyncio.run(tool_registry._handle_glob_search({
            "pattern": "**/*.py",
            "path": "/nonexistent_really_gone_12345",
        }))
        text = _data(result)
        assert "路径不存在" in text, f"缺路径不存在 hint: {text[:200]}"
        assert os.getcwd() in text, f"未回显真实仓库根 {os.getcwd()}: {text[:300]}"

    def test_glob_valid_path_no_halluc_hint(self):
        """glob 搜索存在路径 → 不误报路径不存在。"""
        result = asyncio.run(tool_registry._handle_glob_search({
            "pattern": "*.py",
            "path": os.getcwd(),
        }))
        text = _data(result)
        assert "路径不存在" not in text, f"正常路径误报 hint: {text[:200]}"


class TestGrepPathHallucCorrection:
    def test_grep_missing_path_returns_root_hint(self):
        """grep 搜索不存在路径 → 返回含 '路径不存在' + 当前仓库根。"""
        result = asyncio.run(tool_registry._handle_grep_search({
            "pattern": "def test_",
            "path": "/nonexistent_really_gone_98765",
        }))
        text = _data(result)
        assert "路径不存在" in text, f"缺路径不存在 hint: {text[:200]}"
        assert os.getcwd() in text, f"未回显真实仓库根: {text[:300]}"


class TestExecuteShellPathHallucCorrection:
    def test_shell_find_missing_path_gets_hint(self):
        """execute_shell find 引用不存在路径 → 结果附 '路径不存在' + 真实仓库根 hint。"""
        result = asyncio.run(tool_registry._handle_execute_shell({
            "command": "find /nonexistent_gone_55555 -type f -name '*.py' | wc -l",
            "mode": "local",
            "timeout": 10,
        }))
        text = _shell_text(result)
        assert "路径不存在" in text, f"缺路径不存在 hint: {text[:300]}"
        assert os.getcwd() in text, f"未回显真实仓库根: {text[:400]}"

    def test_shell_ls_missing_path_gets_hint(self):
        """execute_shell ls 引用不存在路径 → 结果附 hint。"""
        result = asyncio.run(tool_registry._handle_execute_shell({
            "command": "ls /nonexistent_gone_66666",
            "mode": "local",
            "timeout": 10,
        }))
        text = _shell_text(result)
        assert "路径不存在" in text, f"缺路径不存在 hint: {text[:300]}"

    def test_shell_valid_path_no_hint(self):
        """execute_shell 正常路径 (ls 存在的目录) → 不触发路径 hint。"""
        result = asyncio.run(tool_registry._handle_execute_shell({
            "command": f"ls {os.getcwd()}",
            "mode": "local",
            "timeout": 10,
        }))
        text = _shell_text(result)
        assert "路径不存在" not in text, f"正常路径误报 hint: {text[:300]}"
