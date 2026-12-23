"""回归: LLM 生成 workflow 脚本的等待上限不能固定 120s（正常生成会被砍死）。

## 现场（2026-10-28 逐 pattern 真机，⑦ 复跑 run 1793190104）

日志（新加的可观测原因第一次发挥作用）：

    20:06:43 WARNING | LLM 写脚本失败 (降级固定模板):
                       LLM 写脚本异常: TimeoutError:

于是 ⑦（设计 → 审查 → 修订 → 落盘）被静默降级成**单 agent**，单 agent 又在
600s 节点超时（`执行超时 (failover 重派 1/1, 600s 内未完成)`），整条 pattern
依然没被跑到。⑩ 之前那次降级也是同一类原因。

根因: `_generate_workflow_once` 里 `asyncio.wait_for(..., timeout=120.0)` 写死。
本机实测单次 LLM 调用常见 80~140s（日志 `LLM 慢调用 138.8s`），而 workflow 脚本
要带完整 GUIDE + 模板，输出 2~8k token —— **120s 必然不够**，每次复杂任务都降级。

修法: 模块级 `_workflow_gen_timeout()`，默认 240s，`XIAOLEI_WORKFLOW_GEN_TIMEOUT`
可覆盖（运维/慢机器兜底）。
"""
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.handlers import chat_handler
from cli.handlers.chat_handler import ChatHandler, _workflow_gen_timeout

_SRC = Path(__file__).resolve().parents[2] / "cli" / "handlers" / "chat_handler.py"


def test_default_is_not_120(monkeypatch):
    monkeypatch.delenv("XIAOLEI_WORKFLOW_GEN_TIMEOUT", raising=False)
    assert _workflow_gen_timeout() >= 240, "120s 会把正常生成砍死（⑦ run 1793190104）"


def test_env_override(monkeypatch):
    monkeypatch.setenv("XIAOLEI_WORKFLOW_GEN_TIMEOUT", "300")
    assert _workflow_gen_timeout() == 300.0


def test_invalid_env_falls_back(monkeypatch):
    monkeypatch.setenv("XIAOLEI_WORKFLOW_GEN_TIMEOUT", "abc")
    assert _workflow_gen_timeout() >= 240


def test_generation_call_uses_helper_not_literal():
    src = _SRC.read_text(encoding="utf-8")
    assert "timeout=_workflow_gen_timeout()" in src
    assert "timeout=120.0" not in src, "生成期还在用裸 120s 字面量 → 复杂任务必降级"


class _SlowRouter:
    async def chat(self, messages, **kwargs):
        await asyncio.sleep(5)
        return "export const meta = {}"


def test_timeout_actually_applied(monkeypatch):
    """行为验证: 上限真被用上（0.2s 预算 + 慢 router → TimeoutError 抛出）。

    原因记录在调用方 `_llm_write_workflow` 的 except 里（真实日志已验证：
    `LLM 写脚本异常: TimeoutError`），这里只锁"上限确实生效"。
    """
    monkeypatch.setenv("XIAOLEI_WORKFLOW_GEN_TIMEOUT", "0.2")
    fake_self = SimpleNamespace(_last_workflow_reject_reason="")
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(
            ChatHandler._generate_workflow_once(fake_self, _SlowRouter(), "写个 workflow")
        )
