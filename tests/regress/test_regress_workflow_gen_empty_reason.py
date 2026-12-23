"""回归: LLM 写 workflow 脚本返回空/占位/提取失败时，降级文案必须带出真实原因。

## 现场（2026-10-28 逐 pattern 真机，⑥ 第二次 / ⑩ 第一次）

两处都只看到一行：

    LLM 写脚本失败，使用固定模板

后面**什么都没有**（`_last_workflow_reject_reason` 是空的）。于是无从判断到底是
限流、超时、后端全挂，还是脚本被命名红线拒收 —— 而 ⑩ 那一次正是 LLM 返回空，
整条 ⑩（DESIGN → 并行模块 → 整合 index.html）被静默降级成**单 agent**，
pattern 根本没被跑到，看日志却看不出任何线索。

`_llm_write_workflow` 的 except 分支早就补了"记原因"（P3 治可观测缺口），
但 `_generate_workflow_once` 的**三条正常返回空的分支**没有记：

  1. `resp` 为空（限流/超时/所有后端均失败）
  2. `resp` 是 `[LLM_MOCK]` 占位（没有可用后端）
  3. 提取不出 `export const meta`（LLM 写了一段散文/半截脚本）

## 修法

三条分支各自写 `self._last_workflow_reject_reason`，降级文案就会显示
"（产物命名红线拒收: <原因>）"，用户一眼看出该重试还是该查配置。

守卫：用 stub router 走真实 `_generate_workflow_once`，断言三种情况都留下原因，
且正常脚本不被误标。
"""
import asyncio
from types import SimpleNamespace

from cli.handlers.chat_handler import ChatHandler


class _StubRouter:
    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    async def chat(self, messages, **kwargs):
        self.calls += 1
        return self.reply


def _run(reply):
    fake_self = SimpleNamespace(_last_workflow_reject_reason="")
    text = asyncio.run(
        ChatHandler._generate_workflow_once(fake_self, _StubRouter(reply), "写个 workflow")
    )
    return text, fake_self._last_workflow_reject_reason


def test_empty_reply_records_reason():
    text, reason = _run("")
    assert text == ""
    assert "空" in reason, f"空返回没留下原因: {reason!r}"
    assert "降级" in reason


def test_llm_mock_placeholder_records_reason():
    text, reason = _run("[LLM_MOCK] 假装写了个脚本")
    assert text == ""
    assert "MOCK" in reason, f"[LLM_MOCK] 没留下原因: {reason!r}"


def test_prose_without_script_records_reason():
    text, reason = _run("好的，我来帮你写一个 workflow：先并行搜索，再汇总。")
    assert text == ""
    assert "提取失败" in reason or "export const meta" in reason, (
        f"提取失败没留下原因: {reason!r}"
    )


def test_valid_script_not_flagged():
    script = (
        'export const meta = { name: "ok", phases: [] }\n'
        "export default async function () {\n"
        '  return await agent(`写 /tmp/x/a_设计.md`, { label: "a" })\n'
        "}\n"
    )
    text, reason = _run("```js\n" + script + "```")
    assert text.startswith("export const meta")
    assert reason == "", f"正常脚本被误标原因: {reason!r}"
