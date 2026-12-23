"""回归守卫: 封装 .sh 脚本 (bash check_0X.sh) 视为 pytest 等价测试入口
(2026-11-10, 小雷考题 02a18345 现场 ⑤b "bash check_03.sh 跑了全绿却判没跑 pytest")

根因一句话:
  小雷考题的批改是 `bash check_0X.sh` (脚本内部才调 pytest), 外层命令文本不含
  "pytest"。completion_contract._test_family 把外层当裸命令 → 与 required="pytest"
  判不同族 → _command_matches_required 返回 False → missing_tests → 完成契约门拒收。
  最正常的"跑批改脚本全绿"完成路径反被判死。

修复位置:
  - core/multi_agent_v2/agents/completion_contract.py
    ① _TEST_CMD_RE 尾巴收紧 + re.ASCII: "pytest 全绿才算过关" 只提取 "pytest",
       不再吞中文说明句当"命令目标"。
    ② _test_family 新增 "shell-script" 族 (bash/sh 执行 .sh)。
    ③ _script_is_test_entry: 脚本名 (check_*/verify*/批改/test_*/run_tests*) 或
       脚本正文含 pytest/test runner → 判测试入口。
    ④ _command_matches_required: shell-script 族 + 测试入口 + required 是 pytest/
       unittest/shell-script 族 → 等价放行。

契约 (守卫断言):
  ① "pytest 全绿才算过关" 提取出 ["pytest"] (不吞中文尾巴)
  ② "pytest tests/test_foo.py -k bar" 提取出完整命令 (路径/选项尾巴保留)
  ③ bash check_0X.sh (脚本名测试入口) 与 required="pytest" 匹配
  ④ 临时 .sh 正文含 pytest → _script_is_test_entry True → 匹配
  ⑤ 非测试入口脚本 (build.sh 只跑 make) 不顶替 pytest (False, 防误杀)
  ⑥ 全量 evaluate_completion_contract: 小雷跑 check_02 + "2 passed" → ok=True
"""
import sys
import os
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.completion_contract import (
    extract_required_test_commands,
    _test_family,
    _command_matches_required,
    _script_is_test_entry,
    evaluate_completion_contract,
)


class TestTightTailExtraction:
    """① ② 提取收紧: 中文说明句不当命令目标, 路径/选项尾巴保留。"""

    def test_chinese_tail_stripped(self):
        cmds = extract_required_test_commands("做完运行 bash 批改.sh，pytest 全绿才算过关。")
        assert cmds == ["pytest"], f"应只提取 pytest, 实际 {cmds}"

    def test_path_tail_kept(self):
        cmds = extract_required_test_commands("运行 pytest tests/test_foo.py -k bar")
        assert cmds == ["pytest tests/test_foo.py -k bar"], f"路径尾巴应保留, 实际 {cmds}"

    def test_backtick_pytest_extracted(self):
        cmds = extract_required_test_commands("运行 `pytest` 全绿")
        assert "pytest" in cmds


class TestShellScriptFamily:
    """③ 封装 .sh 脚本识别 + 测试入口判定。"""

    def test_bash_check_sh_is_shell_script_family(self):
        assert _test_family("bash /x/check_02_assign-seats.sh") == "shell-script"

    def test_check_sh_name_is_test_entry(self):
        assert _script_is_test_entry("bash /Users/Admin/Desktop/小雷考题/local_patch/check_02_assign-seats.sh") is True

    def test_check_sh_matches_pytest_required(self):
        assert _command_matches_required(
            "bash /Users/Admin/Desktop/小雷考题/local_patch/check_02_assign-seats.sh", "pytest"
        ) is True

    def test_body_detected_test_entry(self, tmp_path):
        sh = tmp_path / "check_grade.sh"
        sh.write_text("#!/bin/bash\npython3 -m pytest tests/test_outputs.py -rA\n")
        assert _script_is_test_entry(f"bash {sh}") is True
        assert _command_matches_required(f"bash {sh}", "pytest") is True

    def test_non_test_script_not_pytest_substitute(self, tmp_path):
        """⑤ 非测试入口脚本 (build.sh 只跑 make) 不顶替 pytest。

        这里**故意**用 pytest 自己的 tmp_path (`/…/pytest-of-x/pytest-N/…`):
        旧 `_test_family` 是裸子串判定, 路径里带 "pytest" 就让任何命令都算
        "跑了 pytest" —— 等于把验证器证据门开成"路径带 pytest 就算验证过"。
        词边界收紧后该路径必须仍是 shell-script, 本用例就是那条守卫。
        """
        sh = tmp_path / "build.sh"
        sh.write_text("#!/bin/bash\nmake all\n")
        assert _command_matches_required(f"bash {sh}", "pytest") is False

    def test_plain_bash_ls_not_shell_script_family(self):
        assert _test_family("ls -la /") != "shell-script"


class TestPathSubstringIsNotEvidence:
    """`pytest` 只认命令词位置; 路径片段里的 pytest 不算"跑了 pytest"。"""

    def test_pytest_in_path_not_family(self):
        assert _test_family("bash /tmp/pytest-of-x/pytest-3/build.sh") == "shell-script"
        assert _command_matches_required("bash /tmp/pytest-of-x/pytest-3/build.sh", "pytest") is False

    def test_pytest_as_command_word_still_family(self):
        for cmd in ("pytest", "pytest tests/", "python3 -m pytest",
                    "cd x && pytest -q", "bash -c 'pytest -q'"):
            assert _test_family(cmd) == "pytest", f"{cmd!r} 应仍是 pytest 族"

    def test_pytest_prefixed_dir_not_family(self):
        assert _test_family("/Users/x/pytest_stuff/run.sh") != "pytest"


class TestFullEvaluation:
    """⑥ 02a18345 现场全量复现: 跑 check_02 + "2 passed" → 契约 ok。"""

    def test_xiaolei_02a18345_scenario(self):
        task = "做完运行 bash 批改.sh，pytest 全绿才算过关。"
        results = [{
            "tool_call": {"name": "execute_shell", "arguments": {
                "command": "bash /Users/Admin/Desktop/小雷考题/local_patch/check_02_assign-seats.sh",
                "mode": "local", "timeout": 120}},
            "success": True,
            "result": {"content": [{"text": "collected 2 items\n..\n2 passed in 0.05s"}]},
        }]
        res = evaluate_completion_contract(task, results, can_write=True)
        assert res["ok"] is True, f"小雷跑批改脚本+passed 应判 ok, 实际 {res}"
        assert res["missing_tests"] == []
        assert res["failed_tests"] == []
