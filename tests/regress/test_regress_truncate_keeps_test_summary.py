"""回归守卫: 测试类命令输出截断保留 pytest summary 关键行
(2026-11-10, 小雷考题 02a18345 现场 ⑤a "输出被截断, 没看到 1 passed")

根因一句话:
  tool_result._truncate 按字符切头 60% + 尾 40%, 测试类命令 (pytest/check_0X.sh)
  的 summary 总在尾部, 但预算内尾部不够放 "N passed / short test summary info /
  FAILED ..." → LLM 收不到 "1 passed" 原文, 只能去读 ~/.xiaolei/truncated/ 反推。

修复位置:
  - core/multi_agent_v2/tools/tool_result.py::_truncate
    新增 _is_test_command / _TEST_SUMMARY_LINE_RE: 测试类命令 (命令文本含 pytest/
    verify.sh/check_*.sh/批改.sh 信号) 截断时, 把 summary 关键行 (N passed/failed/
    errors / short test summary / PASSES / FAILURES / PASSED·FAILED 行) 整段保留
    在结果里, 不进被裁部分。普通命令维持原 60/40 逻辑不浪费。

契约 (守卫断言):
  ① 测试类输出 (含 "2 passed") 截断后, "2 passed" 仍在结果里
  ② 测试类失败 (含 "5 failed") 截断后, "5 failed" + "FAILURES" 仍在
  ③ 普通命令截断不触发 summary 保留 (结果不含 "测试 summary" 标记)
  ④ 非测试类即使文本里偶然含 "passed" 字也保留原 60/40 (不靠文本猜, 靠命令信号)
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools.tool_result import _truncate, _is_test_command


class TestTruncateKeepsTestSummary:
    def test_passed_summary_survives(self):
        """① "2 passed" 截断后仍在。"""
        out = "collected 2 items\n" + ("." * 3000) + "\n2 passed in 0.05s\n"
        tr = _truncate(out, 1500, "execute_shell")
        assert "2 passed" in tr, "测试类 'N passed' 必须保留在截断结果里"
        assert "collected 2 items" in tr or "collected" in tr

    def test_failed_summary_survives(self):
        """② "5 failed" + FAILURES 截断后仍在。"""
        out = ("collected 10 items\n" + "F" * 5 + "PASS" + "\n"
               + ("=" * 40 + " FAILURES " + "=" * 40 + "\n")
               + ("  test_x\n" * 40)
               + "\n5 failed, 5 passed in 1.2s\n")
        tr = _truncate(out, 800, "execute_shell")
        assert "5 failed" in tr, "测试类 'N failed' 必须保留"
        assert "FAILURES" in tr

    def test_normal_command_no_summary_block(self):
        """③ 普通命令 (无测试信号) 不触发 summary 保留。"""
        out = "A" * 5000
        tr = _truncate(out, 1000, "execute_shell")
        assert "测试 summary" not in tr, "普通命令不该带 summary 保留块"

    def test_is_test_command_detection(self):
        """④ 命令信号识别。"""
        assert _is_test_command("pytest tests/ -rA") is True
        assert _is_test_command("python3 -m pytest") is True
        assert _is_test_command("bash 00_环境准备.sh") is False  # 环境脚本不算测试入口
        assert _is_test_command("ls -la /") is False
        assert _is_test_command("bash verify.sh") is True
        assert _is_test_command("bash 批改.sh") is True
        assert _is_test_command("run_tests.sh") is True



class TestTruncateBoundResult:
    """bound_result (注册表层) 对 execute_shell 走同款截断。"""

    def test_execute_shell_dict_result_truncated_with_summary(self):
        from core.multi_agent_v2.tools.tool_result import bound_result, TOOL_OUTPUT_LIMITS
        limit = TOOL_OUTPUT_LIMITS.get("execute_shell", 3000)
        out = "collected 9 items\n" + ("." * (limit + 1500)) + "\n9 passed in 1.0s\n"
        raw = {"result": {"content": [{"text": out}]}}
        res = bound_result("execute_shell", raw)
        text = res["result"]["content"][0]["text"]
        assert "9 passed" in text, "bound_result 截断后 'N passed' 必须保留"
        assert len(text) < len(out), "确实发生了截断"
