"""回归守卫: observation→tool 转换必须把工具正文带进 LLM 上下文 (900de45f 真正病根).

## 现场 (oil-pipe 900de45f + 2026-12-18 真 CLI 复现)

agent 反复说"看不到正文/输出被吞"。根因不在 read_file 回执文案, 而在
`react_core._apply_vision_parts` 把 observation 转成 LLM tool 消息时:

    text_content = f"[Tool: {tool_name}] {summary}"   # summary="数据获取成功"

只发摘要、丢了 `content["result"]["data"]` 里的真实正文。LLM 从头到尾只看到
`[Tool: read_file] 数据获取成功`, 正文根本没进上下文 → agent 只能推断"正文被吞"。

证据: 真跑日志 grep task.md 正文="打开这个项目前后端" = 0 次。

## 本守卫锁定的契约

`_apply_vision_parts` 把 role=observation 转成 role=tool 时:
1. content 必须携带 result 里的真实正文 (不是只有 summary);
2. 正文含行范围标记 (📄 path | 行 X-Y/Z) 时必须保留;
3. result 为空/无 data 时仍退回 summary (不回归);
4. 失败 observation 仍用 ERROR 文案 (不回归)。
"""
import sys

import pytest

REPO = "/Volumes/应用及项目扩展/小雷版agent"
sys.path.insert(0, REPO)

from core.multi_agent_v2.agents.react_core import _apply_vision_parts

BODY = ("📄 task.md | 路径: /Users/Admin/.xiaolei/runs/900de45f/task.md | 行 1-7/7\n"
        "1: # 原任务\n"
        "2: /Users/Admin/Desktop/oil-pipe 你看看怎么打开这个项目前后端，包括它的所有端口都要给它打开\n"
        "📊 覆盖: 7/7 行已全部读到")


def _obs(result, success=True, summary="✓ 读取 task.md → 数据获取成功", error=None):
    return {
        "role": "observation",
        "tool_call_id": "call_1",
        "name": "read_file",
        "content": {
            "tool": "read_file",
            "arguments": {"path": "/Users/Admin/.xiaolei/runs/900de45f/task.md"},
            "result": result,
            "success": success,
            "error": error,
            "summary": summary,
        },
    }


def _tool_messages(msgs):
    return [m for m in msgs if m.get("role") == "tool"]


def test_observation_to_tool_carries_full_body():
    """核心: 转换后 tool 消息必须含真实正文与行范围, 不只是'数据获取成功'。"""
    msgs = _apply_vision_parts([_obs({"ok": True, "data": BODY})])
    tools = _tool_messages(msgs)
    assert len(tools) == 1
    content = tools[0]["content"]
    assert "打开这个项目前后端" in content, (
        f"正文没进 LLM tool 消息, agent 只能推断'正文被吞': {content[:200]!r}")
    assert "行 1-7/7" in content, f"行范围标记丢失: {content[:200]!r}"


def test_observation_without_data_falls_back_to_summary():
    """result 无 data 时退回 summary, 不回归 (空结果仍可读摘要)。"""
    msgs = _apply_vision_parts([_obs({"ok": True})])
    tools = _tool_messages(msgs)
    assert len(tools) == 1
    assert "数据获取成功" in tools[0]["content"]


def test_failed_observation_keeps_error():
    """失败 observation 仍用 ERROR 文案, 不回归。"""
    msgs = _apply_vision_parts(
        [_obs({"error": "文件不存在"}, success=False, error="文件不存在")])
    tools = _tool_messages(msgs)
    assert len(tools) == 1
    assert "ERROR" in tools[0]["content"] and "文件不存在" in tools[0]["content"]
