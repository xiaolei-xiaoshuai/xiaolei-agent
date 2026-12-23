"""回归守卫 (2026-10-17 P1 遗留 → 2026-10-18 收口): 沙盒非零退出时的可用信息

来源: `Hermes执行记录/2026-10-17-orchestrate-JS编排链路诊断与修复.md` P1 —
"宿主路径 hint 不覆盖 `ls` 退出码 1 (No such file) 场景"。

实读结论 (2026-10-18): exit_code != 0 → 沙盒 status=FAILED → 走失败分支,
宿主路径检测 hint (a43d975 引入) 在"命令含 ~ + 宿主路径真实存在"时确实注入。
故本条**契约用守卫钉住**, 同时补三处邻接真实缺口:
  1) 非零退出但有 stdout 时整段被吞 (ls 多路径部分成功 / find 权限错误) → 必须保留
  2) grep 类无匹配 (退出码 1 + 无 stderr + 无 stdout) 被标 ❌ 失败 → 降级 ⚠️ + 说明
  3) "No such file" 显式标注为路径类失败, 与宿主路径 hint 衔接

守卫方式: monkeypatch SandboxExecutor 返回受控 SandboxResult, 直接调
`_handle_execute_shell` 断言回给 LLM 的文本 (hermetic: HOME 指向 tmp_path)。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools import tool_registry as tr
from core.tools.sandbox_executor import ExecutionStatus, SandboxResult


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """HOME 指向 tmp_path, 并造出宿主侧真实存在的 ~/Desktop/chess_game/ 目录"""
    home = tmp_path / "home"
    (home / "Desktop" / "chess_game").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def _install_sandbox(monkeypatch, result: SandboxResult):
    """把 SandboxExecutor 换成固定返回 result 的替身"""
    import core.tools.sandbox_executor as sbx

    class _FakeExecutor:
        def __init__(self, *a, **k):
            pass

        async def execute_shell(self, command, limits=None, session_id: str = "", background=False):
            return result

    monkeypatch.setattr(sbx, "SandboxExecutor", _FakeExecutor)


async def _run_shell(command: str) -> str:
    out = await tr._handle_execute_shell({"command": command, "_session_id": "t-hint"})
    return out["result"]["content"][0]["text"]


class TestHostRedirectHintOnExit1:
    def test_ls_missing_in_sandbox_but_exists_on_host_gets_hint(self, fake_home, monkeypatch):
        """10-17 事故原形: 沙盒内 No such file, 宿主 ~/Desktop/chess_game/ 其实存在 → 必须提示"""
        _install_sandbox(monkeypatch, SandboxResult(
            status=ExecutionStatus.FAILED,
            stdout="",
            stderr="ls: cannot access 'chess_game/': No such file or directory",
            exit_code=1,
        ))
        text = None

        import asyncio
        text = asyncio.run(_run_shell("ls ~/Desktop/chess_game/"))

        assert "宿主路径检测" in text, "退出码 1 + No such file 必须注入宿主路径 hint"
        assert "~/Desktop/chess_game" in text
        assert "mode='local'" in text, "hint 要给出可行的替代路径"

    def test_no_hint_when_host_path_absent(self, fake_home, monkeypatch):
        """宿主上也不存在 → 没有 hint, 不能凭空说'真实存在' (防脑补)"""
        _install_sandbox(monkeypatch, SandboxResult(
            status=ExecutionStatus.FAILED,
            stdout="",
            stderr="ls: cannot access 'nope/': No such file or directory",
            exit_code=1,
        ))

        import asyncio
        text = asyncio.run(_run_shell("ls ~/Desktop/nope_missing_dir/"))

        assert "宿主路径检测" not in text

    def test_no_hint_without_tilde(self, fake_home, monkeypatch):
        """命令里没有 ~ → 不触发宿主路径检测 (避免噪音)"""
        _install_sandbox(monkeypatch, SandboxResult(
            status=ExecutionStatus.FAILED,
            stdout="",
            stderr="ls: cannot access '/abs/x/': No such file or directory",
            exit_code=1,
        ))

        import asyncio
        text = asyncio.run(_run_shell("ls /abs/x/"))

        assert "宿主路径检测" not in text


class TestFailureBranchInfoPreserved:
    def test_stdout_not_swallowed_on_nonzero_exit(self, fake_home, monkeypatch):
        """ls 多路径部分成功: stdout 有内容 + stderr 报另一个不存在 → stdout 不能丢"""
        _install_sandbox(monkeypatch, SandboxResult(
            status=ExecutionStatus.FAILED,
            stdout="a.md\nb.md",
            stderr="ls: cannot access '/nope/': No such file or directory",
            exit_code=2,
        ))

        import asyncio
        text = asyncio.run(_run_shell("ls ~/Desktop/chess_game/ /nope/"))

        assert "a.md" in text and "b.md" in text, "非零退出但有 stdout 时必须回传"
        assert "[stdout]" in text
        assert "目标路径不存在" in text, "No such file 要显式标注"

    def test_grep_no_match_labelled_warning_not_failure(self, fake_home, monkeypatch):
        """grep 无匹配 (退出码1 + 无输出) 不是失败: ⚠️ + 说明, 别用 ❌ 诱发重查"""
        _install_sandbox(monkeypatch, SandboxResult(
            status=ExecutionStatus.FAILED,
            stdout="",
            stderr="",
            exit_code=1,
        ))

        import asyncio
        text = asyncio.run(_run_shell("grep -n needle ~/Desktop/chess_game/a.md"))

        assert "⚠️" in text and "grep 类无匹配返回 1 属正常" in text
        assert "❌ 执行失败" not in text
        assert "宿主路径检测" not in text, "grep 无匹配与路径不存在无关, 不注入宿主 hint"

    def test_generic_failure_still_marked_failed(self, fake_home, monkeypatch):
        """真失败 (退出码非 1, 有 stderr) → 仍 ❌ 执行失败 (不误降级)"""
        _install_sandbox(monkeypatch, SandboxResult(
            status=ExecutionStatus.FAILED,
            stdout="",
            stderr="bash: bad_flag: command not found",
            exit_code=127,
        ))

        import asyncio
        text = asyncio.run(_run_shell("bad_flag"))

        assert "❌ 执行失败" in text
        assert "⚠️ 退出码 1" not in text
