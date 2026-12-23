"""回归守卫: 沙盒路径类失败必须带「路径确认纪律」指引 (P0-4, 2026-11-29).

根因 (ARC bench 14/15, 报告 P0-4 修订后口径): 沙盒**共享宿主文件系统**
(bench_15.log:46 实证 `cd /Users/Admin/...` 成功), 24 行 Errno 2 不是沙盒
隔离把目录藏了, 而是**模型猜了不存在的子路径** (`素材/puzzle.json` 实际不存在)
→ 连续 24 次 FileNotFoundError → 撞 36 纯计数墙。

修法是 prompt 级路径鲁棒性指引 (非代码隔离修复):
- execute_python / execute_shell 沙盒失败且输出命中「文件/路径不存在」特征
  (FileNotFoundError / No such file / Errno 2) 时, 回执必须带指引:
  沙盒共享宿主 FS, 绝对路径有效; 先 `listdir`/`ls`/read_file 确认真实
  文件名再引用 — 不要靠猜路径连撞 N 次。
- 守卫: 两条沙盒失败路径 (py/shell) 的命中指引 + 非路径类失败不误带。
"""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 单一口径标记 (tool_registry._sandbox_missing_path_hint 输出必须包含)
MARKER = "先确认"


def _first_text(r):
    return r["result"]["content"][0]["text"]


class TestSandboxMissingPathHint:
    def test_execute_python_sandbox_missing_file_gets_hint(self):
        import asyncio
        from core.multi_agent_v2.tools.tool_registry import _handle_execute_python
        r = asyncio.run(_handle_execute_python({
            "code": "open('/Users/Admin/__p0fix_no_such_file_xyz.json').read()",
            "mode": "sandbox", "timeout": 60,
        }))
        txt = _first_text(r)
        assert "❌" in txt, f"应真失败 (文件确实不存在), 实际: {txt[:200]}"
        assert "FileNotFoundError" in txt or "Errno 2" in txt
        assert MARKER in txt, f"路径类失败必须带确认指引: {txt[-500:]}"
        assert "沙盒" in txt and "共享宿主" in txt, "指引必须说清沙盒共享宿主 FS"

    def test_execute_shell_sandbox_missing_dir_gets_hint(self):
        import asyncio
        from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
        r = asyncio.run(_handle_execute_shell({
            "command": "ls /Users/Admin/__p0fix_no_such_dir_xyz",
            "mode": "sandbox", "timeout": 60,
        }))
        txt = _first_text(r)
        assert "❌" in txt or "退出码 1" in txt
        assert MARKER in txt, f"shell 路径类失败必须带确认指引: {txt[-500:]}"

    def test_non_path_failure_no_hint(self):
        """非路径类失败 (纯运行时错误) 不误带路径指引 — 提示要精准。"""
        import asyncio
        from core.multi_agent_v2.tools.tool_registry import _handle_execute_python
        r = asyncio.run(_handle_execute_python({
            "code": "raise RuntimeError('p0fix_no_path_err')",
            "mode": "sandbox", "timeout": 60,
        }))
        txt = _first_text(r)
        assert "p0fix_no_path_err" in txt, f"应真失败并带错误信息, 实际: {txt[:200]}"
        assert MARKER not in txt, "非路径失败不该带路径确认指引"

    def test_hint_function_input_robustness(self):
        """_sandbox_missing_path_hint 入参稳健性: 非 str (mock SR 的 MagicMock) / None
        不炸 — tests/v2/test_tool_execution::test_sandbox_error 的 mock 用例实锤过
        re.search 收 MagicMock 直接 TypeError。"""
        from unittest.mock import MagicMock
        from core.multi_agent_v2.tools.tool_registry import _sandbox_missing_path_hint
        assert _sandbox_missing_path_hint(MagicMock()) == ""
        assert _sandbox_missing_path_hint(None) == ""
        assert "路径确认纪律" in _sandbox_missing_path_hint(
            "cat: /x: No such file or directory")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
