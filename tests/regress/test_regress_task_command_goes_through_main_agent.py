# tests/regress/test_regress_task_command_goes_through_main_agent.py
"""回归: `/task` `/explore` `/build` 必须走主代理派发 + 汇总 (2026-10-28 简化交接).

## 现场

```
/task "写个文件"
→ _run_with_subagent() → spawn.task() 直连子代理
→ 屏幕上打子代理原文: <task_result> 信封 / <partial> 断点 /
  "⚠️ 子代理未按预期收尾" / "你声明任务完成但系统中没有交付物"
```

用户的话: **"子代理和主代理本质是一样的，主代理只要去对话记录里查子代理完成了
就行了"** —— 用户要看的从来不是子代理的原始流水，是主代理读完之后的汇总。

## 修法

`_run_with_subagent` 改成把活交给 `handle_smart_request_with_history`（普通对话
同一条链路），并给主代理三条硬要求：必须用 `task` 工具派活 / 汇总不许贴 XML /
没跑完就 `read_agent_history` 查。子代理流水只落 `messages` 表，想看就
`/agent watch <id>`。

## 守卫点

1. `_run_with_subagent` 不再直连 `spawn.task`
2. 提示词里必须点名 `task` 工具 + 禁止粘贴 XML + 给 watch 入口
3. 主代理把 XML 信封原样贴回来时, 显示层兜底只取正文
"""
import inspect

from cli.handlers import chat_handler as ch


def _run_with_subagent_src() -> str:
    return inspect.getsource(ch.ChatHandler._run_with_subagent)


def test_task_command_does_not_call_spawn_task_directly():
    src = _run_with_subagent_src()
    assert "from core.multi_agent_v2.agents.subagent.spawn import task" not in src, (
        "子代理快捷命令不该再直连 spawn.task —— 用户只看主代理的汇总"
    )
    assert "await task(" not in src


def test_task_command_goes_through_main_agent():
    src = _run_with_subagent_src()
    assert "handle_smart_request_with_history" in src, (
        "/task 必须走主代理那条链路 (handle_smart_request_with_history)"
    )


def test_hint_forces_task_tool_and_forbids_raw_xml():
    src = _run_with_subagent_src()
    assert "task 工具" in src, "提示词必须点名用 task 工具派子代理"
    assert "不要粘贴" in src, "提示词必须禁止把子代理原始输出/XML 贴给用户"
    assert "read_agent_history" in src, "没跑完时要求主代理去查子代理流水"
    assert "/agent watch" in src, "结尾要给用户'想看过程'的入口"


def test_hint_carries_agent_type_and_request():
    src = _run_with_subagent_src()
    assert "agent_type" in src
    assert "{request}" in src


def test_display_strips_envelope_when_main_agent_pastes_it():
    """主代理偶尔会把 <task …> 信封原样贴回来 —— 显示层兜底只取正文。"""
    envelope = (
        '<task id="abc" state="completed">\n'
        "<summary>写好了</summary>\n"
        "<task_result>\n报告正文\n</task_result>\n"
        "</task>"
    )
    assert ch._subagent_output_for_screen(envelope) == "报告正文"


def test_smart_request_display_has_envelope_safety_net():
    src = inspect.getsource(ch.ChatHandler.handle_smart_request_with_history)
    assert "_subagent_output_for_screen" in src, (
        "主代理答复里出现完整 <task …> 信封时必须过一遍正文提取"
    )
