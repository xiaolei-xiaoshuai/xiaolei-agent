"""回归: 并行 write_file 的 tool_calls / tool 响应必须严格连续 (2026-10-23).

## 现场 (真实评测 feature-first.log)

DeepSeek 返回 400:

    An assistant message with 'tool_calls' must be followed by tool messages
    responding to each 'tool_call_id'. (insufficient tool messages following
    tool_calls message)

根因: 一轮并行两个 `write_file`，`on_tool_invoke` 每处理完一个就立刻把
write_file 的系统观察（role=user）追加进历史，形成：

    assistant(tool_calls=[A, B]) → tool A → user 观察 → tool B

OpenAI 协议要求 assistant 的 tool_calls 后必须**连续**跟齐每个 id 的 tool 消息。
修法:
  1. `on_tool_invoke` 把 additionalContexts / 系统观察攒到整批 tool 消息之后；
  2. `_repair_tool_call_history` 在每次 LLM 调用前兜底重排/补占位/丢孤儿；
  3. 缺失/重复 id 写回唯一 id，保证 assistant 与 tool 两侧一致。

守卫: 不依赖真实 LLM，直接驱动 on_tool_invoke + 历史修复纯函数。
"""
import json
from unittest.mock import patch

import pytest

from core.multi_agent_v2.agents import react_core as rc
from core.multi_agent_v2.agents.middleware import RunContext


def _tc(call_id, name="write_file", args=None):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(args or {}, ensure_ascii=False),
        },
    }


# ── 纯函数: 历史修复 ─────────────────────────────────────────

def test_repair_moves_tool_messages_before_interleaved_user_observation():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            _tc("a", args={"path": "/tmp/a.md", "content": "A"}),
            _tc("b", args={"path": "/tmp/b.md", "content": "B"}),
        ]},
        {"role": "tool", "tool_call_id": "a", "content": "A ok"},
        {"role": "user", "content": "系统观察: A 已验证"},
        {"role": "tool", "tool_call_id": "b", "content": "B ok"},
        {"role": "user", "content": "系统观察: B 已验证"},
    ]
    fixed = rc._repair_tool_call_history(messages)

    assert [m["role"] for m in fixed] == ["assistant", "tool", "tool", "user", "user"]
    assert [m.get("tool_call_id") for m in fixed[1:3]] == ["a", "b"]
    assert fixed[3]["content"].startswith("系统观察")
    assert fixed[4]["content"].startswith("系统观察")


def test_repair_fills_missing_tool_response_without_faking_success():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            _tc("a", args={"path": "/tmp/a.md", "content": "A"}),
            _tc("b", args={"path": "/tmp/b.md", "content": "B"}),
        ]},
        {"role": "tool", "tool_call_id": "a", "content": "A ok"},
        {"role": "user", "content": "继续"},
    ]
    fixed = rc._repair_tool_call_history(messages)

    assert [m["role"] for m in fixed[:3]] == ["assistant", "tool", "tool"]
    assert [m.get("tool_call_id") for m in fixed[1:3]] == ["a", "b"]
    assert "没有产生结果" in fixed[2]["content"]
    assert fixed[3]["role"] == "user"


def test_repair_drops_orphan_tool_message():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            _tc("a", args={"path": "/tmp/a.md", "content": "A"}),
        ]},
        {"role": "tool", "tool_call_id": "a", "content": "A ok"},
        {"role": "tool", "tool_call_id": "ghost", "content": "orphan"},
        {"role": "user", "content": "继续"},
    ]
    fixed = rc._repair_tool_call_history(messages)

    assert [m["role"] for m in fixed] == ["assistant", "tool", "user"]
    assert fixed[1]["tool_call_id"] == "a"


def test_repair_assigns_missing_ids_and_keeps_them_matched():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            {"type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "", "content": "no id"},
    ]
    fixed = rc._repair_tool_call_history(messages)

    ids = [c["id"] for c in fixed[0]["tool_calls"]]
    assert len(ids) == 2 and len(set(ids)) == 2
    assert all(ids)
    assert [m.get("tool_call_id") for m in fixed[1:3]] == ids


# ── 真实 on_tool_invoke: 观察消息必须排在整批 tool 之后 ───────

@pytest.mark.asyncio
async def test_parallel_write_observations_are_deferred_until_after_all_tools(tmp_path):
    p1 = tmp_path / "a.md"
    p2 = tmp_path / "b.md"

    async def fake_parallel(tool_calls, ctx=None, execute_fn=None, max_concurrent=5):
        out = []
        for tc in tool_calls:
            args = tc["function"]["arguments"]
            if isinstance(args, str):
                args = json.loads(args)
            path = args["path"]
            with open(path, "w", encoding="utf-8") as f:
                f.write(args["content"])
            out.append({
                "success": True,
                "result": {"path": path, "bytes": len(args["content"])},
                "quality": "ok",
                "_extra_contexts": [f"extra-{path}"],
            })
        return out

    ctx = RunContext("写两个文件")
    ctx.react_depth = 1
    ctx._pending_reply = "我来写两个文件"
    ctx._pending_tool_calls = [
        _tc("call_a", args={"path": str(p1), "content": "A" * 200}),
        _tc("call_b", args={"path": str(p2), "content": "B" * 200}),
    ]

    mw = rc.ReActCoreMiddleware()
    with patch.object(rc, "execute_tool_calls_parallel", fake_parallel), \
         patch.object(rc, "_persist_step_checkpoint", lambda ctx: None), \
         patch.object(rc, "_record_done_tool", lambda *a, **k: None), \
         patch.object(rc, "_sqlite_log_message", lambda *a, **k: None), \
         patch.object(rc, "_ledger_log_module", lambda *a, **k: None), \
         patch.object(rc, "_db_tool_record", lambda *a, **k: ("x", {})), \
         patch.object(rc, "validate_file_content", lambda *a, **k: []), \
         patch.object(rc, "_has_unfilled_sections", lambda *a, **k: False):
        await mw.on_tool_invoke(ctx)

    history = ctx._conversation_history
    assert history[0]["role"] == "assistant"
    ids = [c["id"] for c in history[0]["tool_calls"]]
    assert ids == ["call_a", "call_b"]

    # 前两条必须是完整、连续的 tool 响应
    assert [m["role"] for m in history[1:3]] == ["tool", "tool"]
    assert [m["tool_call_id"] for m in history[1:3]] == ids

    # 观察/额外上下文只能出现在整批 tool 之后，不能再夹在中间
    assert all(m["role"] != "tool" for m in history[3:])
    assert any(m["role"] == "user" and "Tool context" in m["content"] for m in history[3:])
    assert any(m["role"] == "user" and "系统观察" in m["content"] for m in history[3:])

    # 再跑一次兜底修复，确认历史仍然合法
    fixed = rc._repair_tool_call_history(history)
    assert [m["role"] for m in fixed[:3]] == ["assistant", "tool", "tool"]
    assert [m["tool_call_id"] for m in fixed[1:3]] == ids
