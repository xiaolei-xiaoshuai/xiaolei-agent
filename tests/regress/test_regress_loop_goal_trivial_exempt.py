"""2026-11-29 外层循环 /goal /loop 豁免 P0 trivial 短路回归守卫（现场 0d47ab51）。

根因：外层循环任务「使用ego浏览器来帮我打开魔塔社区注册免费的APIKey」（短文案）
被内层 run_react 的 P0 trivial 短路判成「闲聊」→ 1 轮 1 步 + 执行工具全没收，
每轮内层都是空转，外层看着「执行能力极低」。

修法（双保险，缺一不可）：
  ① loop_handler._build_run_react_fn 的 run_react 调用传 trivial_exempt=True
     —— 批处理驱动永远不触发短路（短任务文案是任务，不是闲聊）；
  ② _TRIVIAL_INTENT_RE 扩列 帮我/打开/注册/登录/点击/下载/浏览/提交
     —— chat 直接输入同类短任务也不再被误短路。
chat（非循环）路径行为不变：trivial_exempt 默认 False。
"""
import inspect

from core.multi_agent_v2.agents.react_core import _is_trivial_prompt


def test_run_react_has_trivial_exempt_param_default_false():
    """run_react 有 trivial_exempt 参数且默认 False（chat 路径语义不变）。"""
    from core.multi_agent_v2.agents import react_core
    params = inspect.signature(react_core.run_react).parameters
    assert "trivial_exempt" in params
    assert params["trivial_exempt"].default is False


def test_shortcut_condition_gates_on_trivial_exempt():
    """短路条件必须同时排除 is_subagent 与 trivial_exempt（源码结构守卫）。"""
    from core.multi_agent_v2.agents import react_core
    src = inspect.getsource(react_core.run_react)
    assert "not is_subagent and not trivial_exempt and _is_trivial_prompt" in src


def test_loop_handler_passes_trivial_exempt_true():
    """外层循环驱动必须豁免短路（否则短任务文案又会被没收工具）。"""
    import cli.handlers.loop_handler as loop_handler
    src = inspect.getsource(loop_handler._build_run_react_fn)
    assert "trivial_exempt=True" in src


def test_incident_task_not_trivial_after_vocabulary_extension():
    """现场事故原文：意图词扩列后不再被判 trivial（双保险之②）。"""
    assert not _is_trivial_prompt("使用ego浏览器来帮我打开魔塔社区注册免费的APIKey")


def test_short_task_without_new_verbs_still_trivial_as_judgment():
    """对照：纯短文案（无任何意图词）判据仍判 trivial —— 说明是
    trivial_exempt 白名单（双保险之①）救的循环，而不是判据失效。"""
    assert _is_trivial_prompt("完成魔塔社区APIKey申请")
