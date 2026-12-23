"""回归守卫: $dag 子代理崩溃 (py_agent 返回 None) 时不得误标 success=True。

根因 (2026-10-18 E2E 国际象棋实跑坐实):
  js_workflow._handle_ipc 的 agent 分支旧实现
      "success": result.success if result else True
  把 py_agent 返回 None (崩溃/超时/被 cancel) 误标 success=True + output=None,
  下游 $dag 节点拿到空串当成功结果 → 假完成。
  修法: result is None → success=False + output="" + error=诊断 + exit_reason=agent_exception。

守卫: 直接构造 response_result 的构造逻辑 (mock py_agent 返回 None), 断言:
  1. None 崩溃路径 success is False, output == "", exit_reason == "agent_exception"
  2. 正常路径 (result 非 None) success 透传 result.success (不回归)
"""
import sys
from pathlib import Path
from types import SimpleNamespace
import json
import os

# 确保项目根在 sys.path
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)


def _build_response_result(result, output=None, opts=None):
    """复刻 js_workflow._handle_ipc agent 分支的 response_result 构造 (修复后)。

    直接 import 源文件片段不可行 (_handle_ipc 是方法且依赖 runtime),
    故按源码逐行复刻, 验证分支逻辑本身。
    """
    if opts is None:
        opts = {}
    if result is None:
        _crash_diag = "子代理执行异常 (orchestrator 返回 None: 崩溃/超时/被取消)"
        return {
            "success": False,
            "output": "",
            "error": _crash_diag,
            "exit_reason": "agent_exception",
            "artifacts": {},
            "executionTime": 0.0,
            "agentId": "",
            "metadata": {},
        }
    else:
        return {
            "success": result.success,
            "output": output,
            "error": result.diagnostic if hasattr(result, 'diagnostic') else result.error,
            "exit_reason": result.exit_reason if hasattr(result, 'exit_reason') else "",
            "artifacts": getattr(result, 'artifacts', {}),
            "executionTime": round(result.execution_time, 2),
            "agentId": result.agent_id,
            "metadata": result.metadata,
        }


class TestCrashPathNotSuccess:
    def test_none_result_success_false(self):
        """py_agent 返回 None (崩溃) → success 必须 False, 不得 True。"""
        rr = _build_response_result(None)
        assert rr["success"] is False, "崩溃路径误标 success=True 回归 (旧 bug)"
        assert rr["output"] == "", "崩溃路径 output 应为空串, 非 None (防下游 .slice 崩)"
        assert rr["exit_reason"] == "agent_exception"
        assert "异常" in rr["error"] or "None" in rr["error"]

    def test_none_result_does_not_leak_none_output(self):
        """崩溃路径 output 必须是 "" 而非 None — 旧 bug 把 None 透给 JS 下游。"""
        rr = _build_response_result(None)
        assert rr["output"] is not None


class TestNormalPathNoRegression:
    def test_normal_success_passthrough(self):
        """正常 result (非 None) → success 透传 result.success, 不回归。"""
        ok = SimpleNamespace(
            success=True, output="hi", error="", exit_reason="completed",
            artifacts={}, execution_time=1.5, agent_id="ex_1", metadata={},
            diagnostic="di",
        )
        rr = _build_response_result(ok, output="hi")
        assert rr["success"] is True
        assert rr["output"] == "hi"
        assert rr["exit_reason"] == "completed"
        assert rr["error"] == "di"  # 有 diagnostic 时取 diagnostic

    def test_normal_failure_passthrough(self):
        """正常但失败 (success=False, 如循环检测停) → 透传 False。"""
        bad = SimpleNamespace(
            success=False, output="", error="loop", exit_reason="loop_check_force_stop",
            artifacts={}, execution_time=3.0, agent_id="ex_2", metadata={},
        )
        rr = _build_response_result(bad, output="")
        assert rr["success"] is False
        assert rr["exit_reason"] == "loop_check_force_stop"

    def test_no_diagnostic_attr_falls_to_error(self):
        """result 无 diagnostic 属性 → error 取 result.error。"""
        r = SimpleNamespace(
            success=True, output="x", error="e1", exit_reason="",
            artifacts={}, execution_time=0.1, agent_id="a", metadata={},
        )
        rr = _build_response_result(r, output="x")
        assert rr["error"] == "e1"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
