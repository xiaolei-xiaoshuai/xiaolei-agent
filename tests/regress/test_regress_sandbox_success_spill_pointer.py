"""回归守卫: 沙盒成功路径超长输出必须带 spill 指针 (P0-3, 2026-11-29).

根因 (ARC 14/15 报告 §5.3 六层漏斗唯一断点): 2026-10-20 起, 本地 shell/python
成功/超时路径截断后都落 `~/.xiaolei/truncated/` 给绝对路径 + "别重跑" 指令,
唯独**沙盒成功**路径 `out[:8000]+err[:2000]` 硬裁不 spill — LLM 拿不到全文,
只能换写法重跑 (oil-pipe 25× execute_shell / bench 36× 同根)。

改法: 沙盒成功出参被截断时 `spill_full_text` 落盘 + 指针行
(「截断 N 字符, 完整输出已存档: <abs>; 用 read_file 读, 不要重跑命令」),
与本地路径同款文案口径。

守卫: execute_python / execute_shell 两条沙盒成功路径, 超长输出必须带
可 read_file 的存档指针 (短输出不带, 不误伤)。
"""
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _first_text(r):
    return r["result"]["content"][0]["text"]


class TestSandboxSuccessSpillPointer:
    def test_execute_python_sandbox_long_output_has_pointer(self):
        import asyncio
        from core.multi_agent_v2.tools.tool_registry import _handle_execute_python
        r = asyncio.run(_handle_execute_python({
            "code": "print('x' * 100_000)", "mode": "sandbox", "timeout": 60,
        }))
        txt = _first_text(r)
        assert "✅" in txt, f"沙盒执行应成功, 实际: {txt[:300]}"
        assert "完整输出已存档" in txt, f"超长输出必须带 spill 指针: {txt[-400:]}"
        m = re.search(r"完整输出已存档: <(\S+)>", txt)
        assert m and os.path.isabs(m.group(1)) and os.path.exists(m.group(1))
        # 指针指令: 读存档别重跑
        assert "read_file" in txt

    def test_execute_python_sandbox_short_output_no_pointer(self):
        import asyncio
        from core.multi_agent_v2.tools.tool_registry import _handle_execute_python
        r = asyncio.run(_handle_execute_python({
            "code": "print(40)", "mode": "sandbox", "timeout": 60,
        }))
        txt = _first_text(r)
        assert "✅" in txt
        assert "完整输出已存档" not in txt, "短输出不该落存档 (不误伤)"

    def test_execute_shell_sandbox_long_output_has_pointer(self):
        import asyncio
        from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
        r = asyncio.run(_handle_execute_shell({
            "command": "python3 -c \"print('y' * 100_000)\"",
            "mode": "sandbox", "timeout": 60,
        }))
        txt = _first_text(r)
        assert "✅" in txt, f"沙盒 shell 应成功, 实际: {txt[:300]}"
        assert "完整输出已存档" in txt, f"超长输出必须带 spill 指针: {txt[-400:]}"
        m = re.search(r"完整输出已存档: <(\S+)>", txt)
        assert m and os.path.exists(m.group(1))


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
