"""回归: `is_verifier_command` 不再基于命令名字正则匹配（2026-12-11 删干净）。

2026-10-26 现场: 模型跑了 `grep -E '(test|spec|check|verify)' -rl .`
找验证入口，无匹配退出码 1。旧代码把 grep 的引号内 `|verify`
误当成验证器命令，导致 `verification_runs` 把它收入，再被退出码 1
判成 fail，阻塞完成门。

2026-12-11 修法: 删除了 `_VERIFIER_CMD_RE` / `_JS_TEST_CMD_RE` 两条白名单正则。
`is_verifier_command` 不再基于命令名字匹配，始终放行，交给
`verification_verdict` 对工具结果做实质判定（退出码 / pass-fail 证据 / 硬失败）。

本文件现在钉住：
  1. `is_verifier_command` 对任意命令都返回 True（不再卡命令名）
  2. `verification_runs` 对每条 execute_shell / execute_python 都记录 verdict
  3. `verification_verdict` 基于输出/退出码判定，不再受命令名影响
"""
from core.multi_agent_v2.agents.verify_claim import (
    is_verifier_command,
    verification_runs,
    verification_verdict,
    latest_verification,
)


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


class TestIsVerifierCommandAlwaysTrue:
    """不再基于命令名字正则匹配，始终放行。"""

    def test_any_command_is_verifier(self):
        for cmd in (
            "grep -E '(test|spec|check|verify)' -rl .",
            'grep -rn "pytest|verify" core/',
            "awk '/check|verify/{print}' log.txt",
            "ls -la",
            "cat check_01.sh",
            "sed -n 1,20p verify.sh",
            "head -20 批改.sh",
            "bash build.sh",
            "bash deploy.sh",
            "python3 -c 'print(1)'",
            "bash verify.sh",
            "pytest tests/v2 -q",
            "python3 validate.py",
            "git clone --depth 1 https://github.com/x/univer",
        ):
            assert is_verifier_command(cmd) is True, cmd


class TestVerificationRunsRecordsAllShellCommands:
    """verification_runs 对每条 shell/python 命令都记录，不再按名字过滤。"""

    def test_ls_enters_runs_verdict_none(self):
        r = _shell_result("ls -la", "total 0")
        runs = verification_runs([r])
        assert len(runs) == 1
        assert runs[0]["command"] == "ls -la"
        assert runs[0]["verdict"] is None  # 无 pass/fail 信号

    def test_grep_no_match_exit1_is_fail(self):
        # grep 无匹配退出码 1 → 由 verification_verdict 基于退出码判 fail
        r = _shell_result("grep verify README.md", "", exit_code=1)
        runs = verification_runs([r])
        assert len(runs) == 1
        assert runs[0]["verdict"] == "fail"

    def test_grep_match_exit0_is_pass(self):
        # grep 有匹配退出码 0 → exit_code == 0 判 pass
        r = _shell_result("grep verify README.md", "README.md\n", exit_code=0)
        runs = verification_runs([r])
        assert len(runs) == 1
        assert runs[0]["verdict"] == "pass"

    def test_python_validate_with_pass_output_is_pass(self):
        # python3 validate.py 自测通过 → 应被认可
        r = _shell_result(
            "python3 validate.py", "全部 9 组自测用例通过 ✅", exit_code=0)
        runs = verification_runs([r])
        assert len(runs) == 1
        assert runs[0]["verdict"] == "pass"

    def test_latest_verification_skips_none(self):
        runs = [
            _shell_result("bash verify.sh", "1/1 checks passed", exit_code=0),
            _shell_result("ls -la", "total 0"),
        ]
        lv = latest_verification(runs)
        assert lv is not None
        assert lv["verdict"] == "pass"
        assert lv["command"] == "bash verify.sh"

    def test_all_none_latest_is_none(self):
        runs = [
            _shell_result("ls -la", "total 0"),
            _shell_result("cat check.sh", "#!/bin/sh\necho hi"),
        ]
        assert latest_verification(runs) is None
