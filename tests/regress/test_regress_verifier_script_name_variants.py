"""回归: 验证器证据门不再基于命令名字正则匹配（2026-12-11 删干净）。

2026-11-10 小雷考题真跑: `bash check_01_sha-puzzle.sh` 返回 0 + `1 passed`,
但 `_VERIFIER_CMD_RE` 不认 `check_01_sha-puzzle.sh`（只认光秃秃的 check.sh/verify.sh），
导致 `verification_runs` 为空，证据门误判"未运行验证器"。

2026-12-11 修法: 删除了 `_VERIFIER_CMD_RE` / `_JS_TEST_CMD_RE` 两条白名单正则。
`is_verifier_command` 始终放行，`verification_runs` 对每条 shell/python 命令都
跑 `verification_verdict`，基于输出/退出码做实质判定。

本文件钉住：
  1. `is_verifier_command` 对任意命令都返回 True（不再卡命令名）
  2. `python3 validate.py` 自测通过 → verification_verdict 判 pass，进入 verification_runs
  3. `verification_runs` 记录所有 shell/python 命令，不再按名字过滤
  4. `latest_verification` 跳过 None，只取 pass/fail
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.verify_claim import (
    is_verifier_command,
    verification_runs,
    verification_verdict,
    latest_verification,
)

CHECK01 = "bash /Users/Admin/Desktop/小雷考题/local_patch/check_01_sha-puzzle.sh 2>&1"


class TestIsVerifierCommandAlwaysTrue:
    """不再基于命令名字正则匹配，始终放行。"""

    def test_any_command_is_verifier(self):
        for cmd in (
            CHECK01,
            "bash /tmp/x/verify_all.sh",
            "./run_tests.sh",
            "bash run_tests_all.sh",
            "bash 批改.sh",
            "bash /Users/Admin/Desktop/小雷考题/local_patch/verify.sh",
            "cd /Users/Admin/Desktop/小雷考题/01_x && python3 -m pytest -q",
            "bash build.sh",
            "bash deploy.sh",
            "cat check_01.sh",
            "grep verify README.md",
            "python3 -c 'print(1)'",
        ):
            assert is_verifier_command(cmd) is True, cmd


class TestPythonValidateSelfTestIsPass:
    """python3 <script>.py 自测通过应被认可（原被 _VERIFIER_CMD_RE 挡在门外）。"""

    def _res(self, text, exit_code=0, success=True):
        full_text = text
        if exit_code is not None:
            full_text = f"{text}\n返回码: {exit_code}"
        return {
            "tool_call": {"name": "execute_shell", "arguments": {"command": "python3 validate.py"}},
            "success": success,
            "result": {"content": [{"text": full_text}]},
        }

    def test_python_validate_pass_output_is_pass(self):
        r = self._res("全部 9 组自测用例通过 ✅")
        assert verification_verdict(r)[0] == "pass"

    def test_python_validate_in_runs(self):
        r = self._res("1 passed in 0.02s")
        runs = verification_runs([r])
        assert len(runs) == 1
        assert runs[0]["verdict"] == "pass"
        assert "validate.py" in runs[0]["command"]
        assert latest_verification([r])["verdict"] == "pass"

    def test_python_validate_failed_output_is_fail(self):
        r = self._res("1 failed, 0 passed in 0.05s")
        assert verification_verdict(r)[0] == "fail"

    def test_hard_failure_beats_exit_zero(self):
        """外层返回 0 但脚本内部 `can't open file` → 仍判 fail。"""
        r = self._res("返回码: 0\npython3: can't open file '/app/pipeline.py'")
        assert verification_verdict(r)[0] == "fail"

    def test_tool_failure_is_fail(self):
        r = self._res("1 passed in 0.02s", success=False)
        assert verification_verdict(r)[0] == "fail"


class TestVerificationRunsAllCommands:
    """verification_runs 对每条 shell/python 命令都记录，不再按名字过滤。"""

    def test_build_script_enters_runs_exit0_pass(self):
        r = _shell_result("bash build.sh", "build ok", exit_code=0)
        runs = verification_runs([r])
        assert len(runs) == 1
        assert runs[0]["command"] == "bash build.sh"
        assert runs[0]["verdict"] == "pass"  # exit_code == 0 → pass

    def test_cat_script_enters_runs_verdict_none(self):
        r = _shell_result("cat check_01.sh", "#!/bin/sh\necho hi")
        runs = verification_runs([r])
        assert len(runs) == 1
        assert runs[0]["verdict"] is None  # 无 exit_code, 无 pass/fail 证据


def _shell_result(command, text, exit_code=None, success=True):
    """把退出码写进文本，供 verification_verdict 的退出码事实通道读取（返回码 N / 退出码 N）。"""
    full_text = text
    if exit_code is not None:
        full_text = f"{text}\n返回码: {exit_code}"
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": success,
        "result": {"content": [{"text": full_text}]},
    }
