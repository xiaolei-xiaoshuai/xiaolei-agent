"""回归守卫：外部测试移植时暴露的 4 个编辑/执行缺口 (2026-10-23).

来源对照：
  - OpenCode `tool-edit.test.ts`:
      * 拒绝 no-op（old == new）
      * 已经应用过的补丁不能重复写
      * 编辑 CRLF 文件必须保留 CRLF
  - Hermes `evals/toolperf_abeval` 的 giant-output 陷阱:
      * 本地 shell 输出被截断时，必须给出完整输出存档路径

这些测试是修复前的红灯；修复在 `tool_registry._handle_edit_file` 和
`_execute_shell_body` 的 local 分支。
"""
import re
import shlex
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.asyncio


async def test_edit_file_noop_is_rejected(tmp_path):
    from core.multi_agent_v2.tools.tool_registry import _handle_edit_file

    target = tmp_path / "noop.txt"
    target.write_text("hello\n", encoding="utf-8")

    result = await _handle_edit_file({
        "path": str(target),
        "old_string": "hello",
        "new_string": "hello",
    })

    assert result.get("ok") is False, result
    assert "相同" in result.get("error", ""), result
    assert target.read_bytes() == b"hello\n"


async def test_edit_file_already_applied_is_reported(tmp_path):
    from core.multi_agent_v2.tools.tool_registry import _handle_edit_file

    target = tmp_path / "applied.txt"
    target.write_text("VALUE = 2\n", encoding="utf-8")

    result = await _handle_edit_file({
        "path": str(target),
        "old_string": "VALUE = 1",
        "new_string": "VALUE = 2",
    })

    assert result.get("ok") is False, result
    assert "已经应用" in result.get("error", ""), result
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"


async def test_edit_file_preserves_crlf_line_endings(tmp_path):
    from core.multi_agent_v2.tools.tool_registry import _handle_edit_file

    target = tmp_path / "crlf.txt"
    target.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")

    result = await _handle_edit_file({
        "path": str(target),
        "old_string": "beta",
        "new_string": "BETA",
    })

    assert result.get("ok") is True, result
    assert target.read_bytes() == b"alpha\r\nBETA\r\ngamma\r\n"


async def test_execute_shell_large_output_has_spill_path(tmp_path):
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell

    result = await _handle_execute_shell({
        "command": f"{shlex.quote(sys.executable)} -c \"print('x' * 12000)\"",
        "mode": "local",
        "timeout": 20,
        "_session_id": "regress-large-shell-output",
    })
    text = result["result"]["content"][0]["text"]

    assert len(text) < 12_000, "大输出没有被截断"
    match = re.search(r"完整输出已存档: <([^>]+)>", text)
    assert match, f"截断结果没有存档路径:\n{text[-800:]}"
    spill = Path(match.group(1))
    assert spill.exists(), f"存档路径不存在: {spill}"
    assert spill.read_text(encoding="utf-8").count("x") >= 12_000
