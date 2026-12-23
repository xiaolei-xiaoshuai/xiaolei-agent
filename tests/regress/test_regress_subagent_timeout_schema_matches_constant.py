"""回归守卫: task 工具的 timeout schema 必须与代码常量同源 (2026-10-30 实跑根因)。

现场（df815254 主代理派 d661c4fa959b）:
  DB 里 task 调用的 result 明写 `子代理执行超时 (300s)`，而代码常量是
  `_SUBAGENT_TIMEOUT = 900`（2026-10-22 从 600 调到 900，注释写明「900s 才够
  读 → 写 → 自检三轮」）。子代理实际跑了 6 次工具 / 5 次 LLM 就被 300s 掐死，
  留下 `rounds_done=0` + 空 partial —— 主代理完全不知道为什么失败。

根因（**schema 与常量漂移，不是"超时该调大"**）:
  `tool_handler.get_task_tool_def()` 的 timeout 参数描述写死了
  `"内层执行上限覆盖(秒), 复杂任务给更长时间用 (默认 300)"`。
  LLM 读 schema 决定参数 —— 它看到"默认 300"就像看到默认值一样，
  主动把复杂任务的 timeout 填成 300，等于用 schema 把常量 900 降档回 300。
  常量改过两次（300→600→900），描述一次没跟。

修法（根因级，防再漂移）:
  description 改为从常量插值 `f"... (不填=默认 {_SUBAGENT_TIMEOUT}s)"`，
  以后调常量，schema 自动跟着走，不需要人记得改第二处。

守卫 (TDD 先红后绿):
  1. timeout 描述里出现当前常量的值。
  2. 描述里的默认值**就是** `_SUBAGENT_TIMEOUT`，不是任何其它数字。
  3. 描述不出现裸的 "300"（除非常量真的是 300 —— 那样也一致，不算漂移）。
  4. 常量改了，描述跟着改（monkeypatch 常量后重建 def 验证插值）。
  5. 语义自洽: 描述必须说明"不填"的行为（不是让人误以为要自己填）。
"""
from __future__ import annotations

import re


def _timeout_desc() -> str:
    from core.multi_agent_v2.agents.subagent.tool_handler import get_task_tool_def

    td = get_task_tool_def()
    props = td.parameters.get("properties", {})
    assert "timeout" in props, f"task schema 没有 timeout 参数: {sorted(props)}"
    return str(props["timeout"].get("description", ""))


class TestTimeoutSchemaMatchesConstant:
    def test_description_contains_current_constant(self):
        """描述里必须出现当前常量值。"""
        from core.multi_agent_v2.agents.subagent.spawn import _SUBAGENT_TIMEOUT

        desc = _timeout_desc()
        assert str(_SUBAGENT_TIMEOUT) in desc, (
            f"timeout 描述没写当前常量 {_SUBAGENT_TIMEOUT}s: {desc!r}"
        )

    def test_description_has_no_stale_300(self):
        """常量不是 300 时，描述里不得出现 300（这就是本次漂移的形状）。"""
        from core.multi_agent_v2.agents.subagent.spawn import _SUBAGENT_TIMEOUT

        if _SUBAGENT_TIMEOUT == 300:
            return  # 常量恰好是 300 时不构成漂移
        desc = _timeout_desc()
        assert "300" not in desc, (
            f"常量已是 {_SUBAGENT_TIMEOUT}s，描述还写着 300 —— "
            f"LLM 会照 schema 主动降到 300: {desc!r}"
        )

    def test_default_number_is_exactly_the_constant(self):
        """描述里出现的所有"默认 N"数字，必须都等于常量。"""
        from core.multi_agent_v2.agents.subagent.spawn import _SUBAGENT_TIMEOUT

        desc = _timeout_desc()
        nums = re.findall(r"默认\s*(\d+)", desc)
        assert nums, f"描述没说默认值是多少，LLM 只能猜: {desc!r}"
        bad = [n for n in nums if int(n) != _SUBAGENT_TIMEOUT]
        assert not bad, (
            f"描述里的默认值与常量 {_SUBAGENT_TIMEOUT} 不一致: {bad} ({desc!r})"
        )

    def test_says_what_happens_when_omitted(self):
        """必须说明"不填"的语义 —— 否则模型会以为自己必须填。"""
        desc = _timeout_desc()
        assert ("不填" in desc) or ("默认" in desc), (
            f"描述没交代不填时的行为: {desc!r}"
        )


class TestDescriptionTracksConstant:
    def test_description_interpolates_at_build_time(self, monkeypatch):
        """改常量 → 重建 def → 描述跟着变（证明是插值，不是巧合对的字面量）。"""
        import core.multi_agent_v2.agents.subagent.tool_handler as th
        import core.multi_agent_v2.agents.subagent.spawn as spawn_mod

        # 常量单源在 spawn；get_task_tool_def 在每次构建时现取 → patch 一处即生效
        monkeypatch.setattr(spawn_mod, "_SUBAGENT_TIMEOUT", 1234)

        td = th.get_task_tool_def()
        desc = str(td.parameters["properties"]["timeout"].get("description", ""))
        assert "1234" in desc, (
            f"描述没跟着常量走（说明是写字面量而非插值）: {desc!r}"
        )


class TestConsumersUseSameConstant:
    def test_handler_clamps_to_constant(self):
        """handler 侧仍以常量为上限（schema 改了不能把钳制也改掉）。"""
        import inspect

        from core.multi_agent_v2.agents.subagent import tool_handler

        src = inspect.getsource(tool_handler._handle_task)
        assert "min(_inner, _SUBAGENT_TIMEOUT)" in src, (
            "task handler 不再把 timeout 钳制到 _SUBAGENT_TIMEOUT —— "
            "LLM 填个天文数字就能让子代理跑满一天"
        )

    def test_executor_guard_still_derived(self):
        """executor 兜底绳仍从常量推导（不回到裸字面量）。"""
        from core.multi_agent_v2.agents import tool_executor as te
        from core.multi_agent_v2.agents.subagent.spawn import (
            _SUBAGENT_TIMEOUT, _SUBAGENT_TIMEOUT_MARGIN,
        )

        expected = _SUBAGENT_TIMEOUT + 2 * _SUBAGENT_TIMEOUT_MARGIN
        assert te.TOOL_TIMEOUTS["task"] == expected, (
            f"TOOL_TIMEOUTS['task'] 应为 {expected}, 实际 {te.TOOL_TIMEOUTS['task']}"
        )
