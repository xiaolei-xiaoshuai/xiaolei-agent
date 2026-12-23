"""回归守卫: task 失败观察必须保留 output 载荷 (保头尾), 不许撕成 dict repr。

来源: 2026-10-28 22:02 真机 (会话 c2d60d5c) + 2026-10-29 07:49 真机
(会话 9c9154f5): task FAIL 的观察被格式化成
"[task] FAIL\n错误: {'success': False, ... 'output': '<task ...'"
—— 错误提取按 error→data→result.error 找, task 的结构化载荷在 **output** 字段,
找不到就掉到 `str(整个dict)[:300]`。后果:
  · <summary> 结论靠运气 (恰好在 XML 前部) 才进模型视野;
  · <subagent_handoff> (did_read/did_write 路径、session_id、fallback_hint)
    在 XML 尾部, **全部被撕掉** — 模型从未见过断点, "自行批量读"无从谈起。

修法: 失败分支在掉 dict-repr 兜底之前先取 `output` 全文, 并对长 error 统一走
"保头尾"截断 (结论在头, handoff 在尾, 两头都活)。
"""

from core.multi_agent_v2.agents.tool_evaluator import format_tool_result

_XML = (
    '<task id="abc123" state="error">\n'
    "<summary>结论：StreamView 是单流时间线渲染器，把活动落成带时间戳的行。</summary>\n"
    "<task_result>\n子代理执行超时 (45s)\n</task_result>\n"
    '<subagent_handoff state="error" session_id="abc123">\n'
    "<did_read>\n  <did_read>/tmp/proj/src/a.py</did_read>\n</did_read>\n"
    "<did_write>\n  <did_write>/tmp/out/summary.md</did_write>\n</did_write>\n"
    "<fallback_hint>\n不必重新派子代理，直接自行批量读取上方 did_read。\n</fallback_hint>\n"
    "</subagent_handoff>\n</task>"
)


def test_task_fail_observation_keeps_handoff():
    """正常长度 output: handoff 全文保留, 不出现 dict-repr 字段。"""
    out = format_tool_result(
        "task",
        {"success": False, "artifacts_dir": "/x/artifacts", "output": _XML},
        success=False,
        arguments={"description": "总结"},
    )
    assert "subagent_handoff" in out, "handoff 卡被 dict-repr 截断撕掉"
    assert "did_write" in out and "/tmp/out/summary.md" in out, "断点路径被撕掉"
    assert "artifacts_dir" not in out, "观察不该是 dict repr"


def test_task_fail_long_output_keeps_head_and_tail():
    """超长 output 走保头尾截断: 结论(头) 与 handoff(尾) 两头都活。"""
    long_xml = (
        '<task id="x" state="error">\n<summary>'
        + "很长的分析结论" * 600
        + "</summary>\n"
        + '<subagent_handoff state="error"><did_write>/tmp/final_report.md</did_write>'
        "</subagent_handoff>\n</task>"
    )
    out = format_tool_result(
        "task", {"success": False, "output": long_xml}, success=False, arguments={},
    )
    assert "很长的分析结论" in out, "保头失败 (结论被截掉)"
    assert "/tmp/final_report.md" in out, "保尾失败 (handoff 被截掉)"


def test_fail_with_real_error_field_unchanged():
    """有真 error 字段的普通失败走老路 (零回归)。"""
    out = format_tool_result(
        "read_file", {"success": False, "error": "文件不存在: /x.py"},
        success=False, arguments={},
    )
    assert "文件不存在: /x.py" in out


def test_no_output_falls_back_to_repr():
    """无 output 字段的 dict 失败 → 仍走 dict-repr 兜底 (零回归)。"""
    out = format_tool_result(
        "execute_shell",
        {"success": False, "data": {"rc": 1}},
        success=False, arguments={"command": "ls"},
    )
    assert "rc" in out or "data" in out
