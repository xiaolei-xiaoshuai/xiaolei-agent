# tests/regress/test_regress_ui_message_ts.py
"""回归守卫: 聊天消息补 ts（2026-10-26 OMB 质感 批 A, additive）。

session_adapter 各消息 append 点补 "ts": time.time()（unix 秒）:
- chat() 落账的 user 消息
- _run_agent / _run_react_core / _run_light 收尾的 assistant 消息（answer / stop / 超时 / 错误 / 命令）

用途 = 前端聊天列日期分隔 + 时间戳数据源。XlbMessage.ts 可选, 旧快照/回放行
无 ts 时 get_session 原样透传不炸、前端降级不显时间戳/不插分隔。

锁 3 条:
1. user 路径: chat() 落账 user 消息带 ts(float, 接近 time.time());
2. assistant 路径: 信任模式 _run_agent 收尾 append 的 assistant 消息带 ts;
3. 旧快照(无 ts)经 get_session 透传不炸, 该消息 ts 缺席。
"""

import asyncio
import time
from unittest.mock import patch

from api.routes import session_adapter


def _seed(sid, status="idle", messages=None):
    session_adapter._sessions[sid] = {
        "messages": messages if messages is not None else [],
        "model": "default",
        "auto_approve": True,
        "status": status,
        "created": 0.0,
    }


def test_user_message_carries_ts(monkeypatch):
    sid = "ui-ts-user"
    _seed(sid)
    # 挡掉真引擎: chat() 里 asyncio.create_task(_run_agent(...)) — 换成 no-op
    async def _noop(*a, **kw):
        return

    monkeypatch.setattr(session_adapter, "_run_agent", _noop)

    req = session_adapter.ChatReq(message="你好", slash=False)
    before = time.time()
    asyncio.run(session_adapter.chat(sid, req))

    user_msgs = [m for m in session_adapter._sessions[sid]["messages"] if m["role"] == "user"]
    assert user_msgs, "user 消息未落账"
    ts = user_msgs[0].get("ts")
    assert isinstance(ts, (int, float)), f"user 消息缺 ts: {user_msgs[0]!r}"
    assert before - 1 <= ts <= time.time() + 1


def _drive_agent(sid, result):
    """驱动信任模式 _run_agent (mock run_unified), 返回落账后 session。"""
    _seed(sid, status="running", messages=[{"role": "user", "content": "你好", "ts": time.time()}])
    q = asyncio.Queue()

    def _fake_run_unified(msg, **kw):
        return result

    with patch("core.multi_agent_v2.agents.unified_agent.run_unified", new=_fake_run_unified):
        asyncio.run(session_adapter._run_agent(sid, "你好", q))
    return session_adapter._sessions[sid]


def test_assistant_answer_carries_ts():
    s = _drive_agent(
        "ui-ts-agent",
        {
            "success": True,
            "answer": "你好！",
            "iterations": 1,
            "tool_results": [],
            "exit_reason": "completed_with_answer",
            "phase": "done",
            "diagnostic": "",
            "error": "",
        },
    )
    asst = [m for m in s["messages"] if m["role"] == "assistant"]
    assert asst, "assistant 消息未落账"
    ts = asst[-1].get("ts")
    assert isinstance(ts, (int, float)), f"assistant 消息缺 ts: {asst[-1]!r}"
    assert time.time() - ts <= 60


def test_old_snapshot_without_ts_survives_get_session():
    _seed(
        "ui-ts-legacy",
        status="idle",
        messages=[{"role": "user", "content": "旧会话无 ts"}],  # 旧格式: 无 ts 键
    )
    out = session_adapter.get_session("ui-ts-legacy")
    assert out["messages"][0]["content"] == "旧会话无 ts"
    assert "ts" not in out["messages"][0]
