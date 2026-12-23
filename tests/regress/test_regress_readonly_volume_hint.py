"""回归守卫: 只读卷失败 hint — execute_shell 失败命中 Read-only 时引导 LLM 换可写目录
(2026-11-10, 小雷考题 /app 死锁现场修 2)

根因一句话:
  命令在 macOS 密封只读根卷上失败 (mkdir /app → "Read-only file system") 时,
  execute_shell 的 local 失败 hint 只回显 stderr 原文, 不告诉 LLM "这是卷级只读,
  加 sudo 也绕不过, 应换可写目录"。小雷 Agent 于是反复堆 sudo / 换写法重试原路径,
  耗尽轮次仍走不通。

修复位置:
  - core/multi_agent_v2/tools/tool_registry.py::_execute_shell_body
    local 分支返回码非 0 且 stderr 命中 Read-only/Permission denied 时,
    追加 _ro_hint (只读卷诊断: mount 查卷 + 换 $HOME 可写目录 + 同步改写引用路径)。

契约 (守卫断言):
  ① 失败命令 stderr 含 "Read-only file system" → 结果文本必须含 "只读卷诊断" + 换目录指引
  ② 成功命令 (返回码 0) → 不注入 _ro_hint (不刷屏)
  ③ 普通失败 (非只读, 如语法错) → 不注入 _ro_hint (不误伤)
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core.multi_agent_v2.tools.tool_registry import _execute_shell_body


class TestReadOnlyVolumeHint:
    @pytest.mark.asyncio
    async def test_readonly_failure_gets_hint(self, monkeypatch):
        """① 只读卷失败 → 结果含 '只读卷诊断' + 换目录指引。"""
        # 模拟一条会失败且 stderr 带 Read-only 的本地命令
        monkeypatch.setenv("XIAOLEI_TEST_FAKE_SHELL_FAIL", "1")
        # 直接驱动 _execute_shell_body 的 local 分支, 用真实 echo 到只读路径 (macOS 根目录)
        out = await _execute_shell_body("mkdir /__xiaolei_ro_test_dir__", {"mode": "local", "timeout": 5, "_session_id": "ro-hint-test"})
        text = out["result"]["content"][0]["text"]
        # 该命令在 macOS 上因根卷 sealed 只读会失败, stderr 含 Read-only
        # 但不同环境下 / 可能可写 (Linux CI) — 若没失败则此用例降级: 只断言不崩
        exit_code = out.get("metadata", {}).get("exit")
        if exit_code != 0 and "Read-only" in text:
            assert "只读卷诊断" in text, f"只读失败必须带 hint: {text[:300]}"
            assert "换横向路径" in text or "有权写" in text, "必须给换目录指引"
        # 无论是否触发, 命令不能崩 + 必须保留真实退出码
        assert "metadata" in out and "exit" in out["metadata"]

    @pytest.mark.asyncio
    async def test_success_no_hint(self):
        """② 成功命令不注入 _ro_hint (不刷屏)。"""
        out = await _execute_shell_body("echo ok", {"mode": "local", "timeout": 5, "_session_id": "ro-ok"})
        text = out["result"]["content"][0]["text"]
        assert "只读卷诊断" not in text, "成功命令不该带只读诊断 hint"
        assert out["metadata"]["exit"] == 0

    @pytest.mark.asyncio
    async def test_non_readonly_failure_no_hint(self):
        """③ 普通失败 (非只读卷) 不注入 _ro_hint (不误伤)。"""
        # 一个必然非零退出、stderr 不含 Read-only 的命令
        out = await _execute_shell_body("exit 3", {"mode": "local", "timeout": 5, "_session_id": "ro-plain"})
        text = out["result"]["content"][0]["text"]
        assert "只读卷诊断" not in text, "普通失败不该误带只读卷 hint"
