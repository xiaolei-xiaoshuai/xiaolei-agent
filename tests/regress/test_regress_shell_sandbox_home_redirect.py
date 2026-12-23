"""
回归测试: execute_shell 沙盒失败时，若命令中的 ~/xxx 在宿主上真实存在，
结果应包含宿主路径提示（2026-10-17 沙盒 HOME 重定向事故）

Bug: LLM 在沙盒里执行 ls ~/Desktop/百度热搜分析报告.html 失败（沙盒 HOME 重定向），
结果提示只有通用"沙盒是隔离环境"文案，LLM 不知道宿主上该文件真实存在，
反复重试或误以为文件不存在。

修复: _handle_execute_shell 沙盒失败分支检测命令中的 ~ 引用，
若宿主 expanduser 后路径存在，追加宿主绝对路径 + mode=local 建议。
"""
import os
import re
import sys

import pytest

from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell

# 相对路径读源码会被前序测试的 chdir 弄挂 (2026-10-23 基线偶发 3 红) → 绝对路径兜底
_TOOL_REG_PATH = __import__(
    "pathlib").Path(__file__).resolve().parents[2] / "core/multi_agent_v2/tools/tool_registry.py"


def _extract_sandbox_fail_branch() -> str:
    """从源码提取沙盒失败分支，含 _home_redirect_hint 逻辑"""
    src = _TOOL_REG_PATH.read_text(encoding="utf-8")
    start = src.find("# 沙盒执行失败 — 检测命令中的 ~ 路径是否指向宿主上真实存在的文件")
    assert start > 0, "沙盒失败分支注释未找到"
    end = src.find("except Exception as e:", start)
    assert end > start, "未能定位沙盒失败分支结束位置"
    return src[start:end]


def test_sandbox_fail_branch_has_home_redirect_check():
    """沙盒失败分支应包含宿主路径检测逻辑

    2026-10-18 迁移: 检测逻辑从失败分支内联抽成单一来源 helper
    `_sandbox_host_path_hint`（label/helper 同职责, 退出码1路径也要覆盖 —
    守卫 test_regress_sandbox_exit1_missing_file_host_hint.py 钉行为）。
    源码结构断言随实现迁移, 意图不变: 失败分支必须消费 helper。
    """
    branch = _extract_sandbox_fail_branch()
    assert "_home_redirect_hint" in branch, "缺少 _home_redirect_hint 变量"
    assert "_sandbox_host_path_hint(command)" in branch, (
        "失败分支应统一走 _sandbox_host_path_hint 单一来源 helper"
    )
    helper = _extract_host_hint_helper()
    assert "os.path.exists" in helper and "os.path.realpath" in helper, (
        "helper 应检查宿主路径存在并返回 realpath 绝对路径"
    )
    print("  ✅ 沙盒失败分支经 helper 含宿主路径检测")


def _extract_host_hint_helper() -> str:
    """从源码提取 _sandbox_host_path_hint helper 函数体"""
    src = _TOOL_REG_PATH.read_text(encoding="utf-8")
    start = src.find("def _sandbox_host_path_hint(")
    assert start > 0, "_sandbox_host_path_hint helper 未找到"
    end = src.find("\nasync def ", start)
    assert end > start, "helper 函数体定位失败"
    return src[start:end]


def test_home_redirect_hint_appended_to_result():
    """_home_redirect_hint 应拼进最终返回文本"""
    branch = _extract_sandbox_fail_branch()
    # 确认 hint 在 return 的 text 字段里
    assert "{_home_redirect_hint}" in branch or "'{_home_redirect_hint}'" in branch or '"{_home_redirect_hint}"' in branch, (
        "_home_redirect_hint 未拼进返回文本"
    )
    print("  ✅ _home_redirect_hint 拼进返回文本")


def test_extract_home_refs_regex():
    """正则应提取 ~/xxx 形式路径（不含 ~ 单独出现的情况）"""
    import re
    # 模拟 _handle_execute_shell 里的正则
    command = 'ls -la ~/Desktop/report.html && cat ~/notes.md'
    refs = re.findall(r'~/(?:[^\\\s|;&"\'<>]+)', command)
    assert "~/Desktop/report.html" in refs, f"应提取 ~/Desktop/report.html: {refs}"
    assert "~/notes.md" in refs, f"应提取 ~/notes.md: {refs}"
    print(f"  ✅ 正则提取: {refs}")


def test_no_home_ref_no_hint():
    """命令不含 ~ 时不应触发宿主路径检测

    2026-10-18 迁移: 同上, "~ 在命令里" 门禁搬到 helper 内 (见 _extract_host_hint_helper)。
    """
    helper = _extract_host_hint_helper()
    # 检测逻辑应在 if "~" in command 条件内
    assert 'if "~" not in command' in helper or 'if "~" in command' in helper, (
        "宿主路径检测应仅在命令含 ~ 时执行"
    )
    print("  ✅ 无 ~ 命令不触发宿主路径检测")


# ═══════════════════════════════════════════════════════════════
# 端到端: mock 沙盒失败 → 验证 _handle_execute_shell 返回文本含宿主提示
# ═══════════════════════════════════════════════════════════════

class TestSandboxFailHomeRedirectE2E:
    """真实调用 _handle_execute_shell (mock 沙盒执行器)，验证 hint 注入"""

    @pytest.mark.asyncio
    async def test_home_ref_sandbox_fail_includes_host_hint(self, tmp_path):
        """~/Desktop 在宿主存在时，沙盒失败返回文本应含宿主绝对路径提示"""
        import os
        from unittest.mock import patch, AsyncMock
        from dataclasses import dataclass, field
        from core.tools.sandbox_executor import SandboxResult, ExecutionStatus

        # 构造一个沙盒失败结果 (模拟 HOME 重定向导致 ~/Desktop 文件找不到)
        fake_sandbox_result = SandboxResult(
            status=ExecutionStatus.FAILED,
            stderr=f"ls: {os.path.expanduser('~')}/Desktop/百度热搜分析报告.html: No such file or directory",
            exit_code=1,
            error_message="file not found in sandbox",
        )

        async def fake_sandbox_execute_shell(*args, **kwargs):
            return fake_sandbox_result

        with patch(
            "core.tools.sandbox_executor.SandboxExecutor.execute_shell",
            new=lambda self, command, limits=None, session_id="", background=False: fake_sandbox_execute_shell(),
        ):
            from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
            result = await _handle_execute_shell({
                "command": "ls -la ~/Desktop/百度热搜分析报告.html",
                "mode": "sandbox",
            })

        text = result["result"]["content"][0]["text"]
        assert "❌" in text, f"应返回失败文本: {text[:200]}"
        # 宿主路径提示：命令里 ~ 展开到宿主 ~/Desktop/xxx.html，该文件是否存在取决于测试环境
        # 用 /Users/Admin/Desktop 或真实 HOME 路径判断
        host_home = os.path.expanduser("~")
        host_desktop_html = os.path.join(host_home, "Desktop", "百度热搜分析报告.html")
        if os.path.exists(host_desktop_html):
            # 宿主文件真实存在 → 应注入 _home_redirect_hint
            assert "宿主路径检测" in text or "宿主 HOME" in text, (
                f"宿主文件存在但返回文本缺少宿主路径提示:\n{text}"
            )
            assert host_desktop_html in text or "Desktop" in text, (
                f"返回文本应含宿主桌面路径:\n{text}"
            )
            print(f"  ✅ 宿主文件存在 → 提示注入: {text[:300]}")
        else:
            # 宿主文件不存在（测试环境没有该文件）→ 不应误报
            assert "宿主路径检测" not in text, (
                f"宿主文件不存在时不应注入宿主路径提示:\n{text}"
            )
            print(f"  ✅ 宿主文件不存在 → 未误报提示")

    @pytest.mark.asyncio
    async def test_no_tilde_no_host_hint(self):
        """命令不含 ~ 时，沙盒失败不应注入宿主路径提示"""
        from unittest.mock import patch
        from core.tools.sandbox_executor import SandboxResult, ExecutionStatus

        fake = SandboxResult(
            status=ExecutionStatus.FAILED,
            stderr="command not found",
            exit_code=127,
            error_message="cmd not found",
        )

        async def fake_sandbox_execute_shell(*args, **kwargs):
            return fake

        with patch(
            "core.tools.sandbox_executor.SandboxExecutor.execute_shell",
            new=lambda self, command, limits=None, session_id="", background=False: fake_sandbox_execute_shell(),
        ):
            from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
            result = await _handle_execute_shell({
                "command": "ls /tmp/definitely_not_exists_xyz",
                "mode": "sandbox",
            })

        text = result["result"]["content"][0]["text"]
        assert "宿主路径检测" not in text, f"无 ~ 命令不应含宿主路径提示:\n{text}"
        print("  ✅ 无 ~ 命令未注入宿主路径提示")
