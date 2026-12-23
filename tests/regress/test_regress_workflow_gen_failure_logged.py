"""回归守卫: P3 — LLM 写脚本失败时记录具体原因

背景 (2026-10-27 15:20 事故 + 17:25 实测):
  /orchestrate 降级到固定模板"单Agent执行"时, 用户只看到
  "LLM 写脚本失败, 使用固定模板" (或降级文案里带"产物命名红线拒收: ..."),
  但 LLM 写脚本异常 (全挂/超时/任意 Exception) 的**具体原因**被
  `except Exception: return ""` 静默吞掉 → 降级文案里 `getattr(self,
  "_last_workflow_reject_reason", "")` 为空 → 用户/开发者无法区分
  "是 LLM 全挂还是 lint 拒收"。

治法:
  _llm_write_workflow 的 except 块把异常类型+摘要写进
  self._last_workflow_reject_reason + log_warning + logger,
  降级文案 (chat_handler.py:881) 会把原因展示出来。

守卫点 (TDD 先红后绿):
  1. LLM 写脚本抛异常 → _last_workflow_reject_reason 非空且含异常信息
  2. 正常成功路径 → _last_workflow_reject_reason 清空 (不残留旧值)
  3. 源码守卫: except 块必须有 _last_workflow_reject_reason 赋值 (防回退)
"""
import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


class _FakeRouter:
    """模拟 LLM 路由器, 可注入异常/返回。"""

    def __init__(self, chat_result="", chat_raises=None, available=True):
        self._chat_result = chat_result
        self._chat_raises = chat_raises
        self._available = available
        self.calls = 0

    async def chat(self, messages, temperature=0.7, max_tokens=4096, model=None, tools=None):
        self.calls += 1
        if self._chat_raises:
            raise self._chat_raises
        return self._chat_result

    def is_available(self):
        return self._available

    def get_model(self):
        return "test-model"

    async def simple_chat(self, user_message, system_prompt=None, temperature=0.7, max_tokens=None):
        # pattern 匹配调用
        return "⑩"


def _make_handler():
    """构造一个最小 ChatHandler, 绕过 __init__ 依赖 (只测 _llm_write_workflow)。"""
    from cli.handlers.chat_handler import ChatHandler

    h = ChatHandler.__new__(ChatHandler)  # 跳过 __init__
    h.cli = MagicMock()
    h._forced_pattern = ""
    h._last_workflow_reject_reason = ""
    # _prompt_template 被 _llm_write_workflow 引用
    h._prompt_template = "task: {{task}}"
    return h


def test_workflow_gen_failure_records_reason(monkeypatch):
    """LLM 写脚本抛异常 → _last_workflow_reject_reason 记录具体原因。"""
    import cli.handlers.chat_handler as ch

    h = _make_handler()
    fake_router = _FakeRouter(chat_raises=RuntimeError("provider 全挂 402 欠费"))
    monkeypatch.setattr("core.engine.llm_backend.get_llm_router", lambda: fake_router)

    result = asyncio.run(h._llm_write_workflow("在桌面写一个游戏"))
    assert result == "", "LLM 异常应返回空串 (降级)"
    # P3 核心断言: 原因被记录 (旧实现这里恒为 "")
    assert h._last_workflow_reject_reason, "LLM 写脚本失败必须记录原因 (P3)"
    assert "LLM 写脚本异常" in h._last_workflow_reject_reason, (
        f"原因应含异常标记, 实际 {h._last_workflow_reject_reason!r}"
    )
    assert "RuntimeError" in h._last_workflow_reject_reason, (
        f"原因应含异常类型, 实际 {h._last_workflow_reject_reason!r}"
    )


def test_workflow_gen_failure_reason_shown_in_fallback(monkeypatch):
    """记录的原因会被降级文案 (run_ad_hoc 里 getattr 读取) 展示。"""
    import cli.handlers.chat_handler as ch

    h = _make_handler()
    fake_router = _FakeRouter(chat_raises=TimeoutError("LLM 写脚本 120s 超时"))
    monkeypatch.setattr("core.engine.llm_backend.get_llm_router", lambda: fake_router)

    asyncio.run(h._llm_write_workflow("在桌面写一个游戏"))
    # 模拟 run_ad_hoc 降级文案读取 (chat_handler.py:879)
    _reason = getattr(h, "_last_workflow_reject_reason", "")
    assert _reason and "TimeoutError" in _reason, (
        f"降级文案应拿到超时原因, 实际 {_reason!r}"
    )


def test_workflow_gen_success_clears_old_reason(monkeypatch):
    """正常成功路径 → _last_workflow_reject_reason 被清空 (不残留旧值)。"""
    import cli.handlers.chat_handler as ch

    h = _make_handler()
    # 预置一个旧值, 验证成功路径会清掉
    h._last_workflow_reject_reason = "旧原因(应被清)"
    fake_router = _FakeRouter(chat_result="""
export const meta = { name: "t", description: "d" }
export default async function() {
    return await agent("任务", { label: "x" })
}
""")
    monkeypatch.setattr("core.engine.llm_backend.get_llm_router", lambda: fake_router)

    result = asyncio.run(h._llm_write_workflow("任务"))
    assert result, "成功应返回脚本"
    # 成功路径 _last_workflow_reject_reason 应为空 (旧值被清)
    assert h._last_workflow_reject_reason == "", (
        f"成功路径应清空旧原因, 实际 {h._last_workflow_reject_reason!r}"
    )


def test_chat_handler_patched_code_exists():
    """源码级守卫: _llm_write_workflow 的 except 块必须记录原因。"""
    p = Path(__file__).resolve().parents[2] / "cli" / "handlers" / "chat_handler.py"
    src = p.read_text(encoding="utf-8")
    # except 块里必须给 _last_workflow_reject_reason 赋值 (防回退成静默 return "")
    # 找 _llm_write_workflow 函数体, 检查 except 分支
    m = __import__("re").search(
        r"except Exception as e:.*?_last_workflow_reject_reason\s*=",
        src, __import__("re").DOTALL)
    assert m, (
        "_llm_write_workflow 的 except 块必须把原因写进 _last_workflow_reject_reason "
        "(P3 防回退: 旧实现是 `except Exception: return \"\"` 静默吞)"
    )
    # 不能还有旧的静默 except (无变量名 + 直接 return)
    assert "except Exception:\n            return \"\"" not in src, (
        "还存在静默 except 吞异常 (P3 未改干净)"
    )
