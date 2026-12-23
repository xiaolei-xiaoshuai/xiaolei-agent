"""回归: write_file/edit_file 改 .py 后必须删掉对应 .pyc (2026-10-23).

## 现场 (能力测试 test_agent_efficiency_capabilities)

最小修复闭环里：

    return a - b   →   return a + b

两个文件内容等长，且编辑发生在同一秒内。Python 的 `.pyc` 失效依据是
源文件 mtime(秒级) + size —— 两者都没变，第二次 pytest 仍加载旧 bytecode，
继续报 `assert -1 == 5`。Agent 会误判"修复无效"，然后重复改同一处。

修法: `_handle_write_file` / `_handle_edit_file` 成功落盘后调用
`_invalidate_bytecode()`，删掉该源文件对应的 `__pycache__/<stem>.*.pyc`。
"""
import py_compile
from pathlib import Path

import pytest

from core.multi_agent_v2.tools.tool_registry import (
    _handle_edit_file,
    _handle_write_file,
)


@pytest.mark.asyncio
async def test_edit_file_removes_stale_bytecode(tmp_path):
    src = tmp_path / "calc.py"
    src.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    pyc = py_compile.compile(str(src), doraise=True)
    assert pyc and Path(pyc).exists()

    result = await _handle_edit_file({
        "path": str(src),
        "old_string": "return a - b",
        "new_string": "return a + b",
    })

    assert result.get("ok") is True, result
    assert not Path(pyc).exists(), "edit_file 后旧 pyc 仍在"


@pytest.mark.asyncio
async def test_write_file_removes_stale_bytecode(tmp_path):
    src = tmp_path / "mod.py"
    src.write_text("VALUE = 1\n", encoding="utf-8")
    pyc = py_compile.compile(str(src), doraise=True)
    assert pyc and Path(pyc).exists()

    result = await _handle_write_file({
        "path": str(src),
        "content": "VALUE = 2\n",
    })

    assert result.get("ok") is True, result
    assert not Path(pyc).exists(), "write_file 后旧 pyc 仍在"
