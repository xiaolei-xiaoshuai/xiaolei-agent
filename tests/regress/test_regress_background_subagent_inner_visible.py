"""回归: 后台子代理的"外壳"必须代理"内层"结果。

2026-10-22 dive 真机 (`9c67867c`):
  `task(background=True)` 返回外壳 `a374d4d5cbea` (0 条消息, metadata={}),
  内层 `572005c51717` 有 45 条消息 / 12 个文件 / 6 章正文 / partial。
  `read_agent_history(外壳)` 只读外壳 → "无流水"; 主代理看不到内层已经读完
  12 个文件、也看不到 seq=25 的 6 章正文, 只好在 19:14 回退重派 chapter1-3。
  同时 waiter 子代理 (`572b0c71d025`) 盯的也是外壳 id, 300s 超时。

修复语义:
  1) `spawn_background._bg_run` 收尾时把内层的 session_id / partial /
     files_touched / 正文 / 真实 state 合并进外壳 metadata;
  2) `read_agent_history(外壳)` 自动解析到内层, 读内层流水 + 内层 partial;
  3) 外壳的 state 保留内层真实 state (interrupted / completed / error),
     不再一律压成 completed/error。

守卫目标 (hermetic: mock spawn_subagent, 不跑真 LLM; conftest 把状态目录指到 tmp):
  1) 内层 `llm_unavailable_suspended` → 外壳 metadata 带 inner_session_id /
     partial.files_read / 6 章正文, state=interrupted
  2) `read_agent_history(外壳)` 读到内层消息, 不是空流水
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.subagent import mailbox as mb_mod
from core.multi_agent_v2.agents.subagent import spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.types import AgentProfile
from core.multi_agent_v2.tools.tool_registry import _handle_read_agent_history


def _reset():
    mb_mod._mailboxes.clear()


_FAKE_TEXT = "## 第1章 …\n## 第6章 …\n\n六个 notebook 的正文分析。"
_FAKE_PARTIAL = {
    "rounds_done": 2,
    "files_read": [
        "/dive/documents/chapter1/dive-tuning.ipynb",
        "/dive/documents/chapter2/dive-prompting.ipynb",
    ],
    "resumable": True,
    "state": "interrupted",
    "session_id": "inner_p01",
}


async def _run_bg_with_inner_suspend():
    """跑 spawn_background 的 _bg_run (spawn_subagent 被 mock 成内层挂起)。"""
    _reset()
    fake_result = {
        "success": False,
        "output": _FAKE_TEXT,
        "session_id": "inner_p01",
        "error": "LLM 服务暂不可用（所有后端均失败）",
        "state": "interrupted",
        "partial": dict(_FAKE_PARTIAL),
    }
    with patch.object(spawn_mod, "spawn_subagent",
                      AsyncMock(return_value=fake_result)):
        outer_sid = await spawn_mod.spawn_background(
            task_description="后台分析 chapter1-6",
            parent_id="parent_p01",
        )
        # _bg_run 是 ensure_future 出去的: 轮询到 mailbox release (= 收尾完成)
        for _ in range(300):
            await asyncio.sleep(0.01)
            if outer_sid not in mb_mod._mailboxes:
                break
        else:
            raise AssertionError("_bg_run 未在 3s 内收尾")
    return outer_sid


async def test_bg_wrapper_carries_inner_partial_and_text():
    outer_sid = await _run_bg_with_inner_suspend()

    sess = spawn_mod.get_session_manager().get(outer_sid)
    assert sess is not None, "外壳 session 必须存在"

    assert sess.metadata.get("inner_session_id") == "inner_p01", (
        f"外壳必须记住内层 session_id; metadata={sess.metadata!r}"
    )
    partial = sess.metadata.get("partial") or {}
    assert partial.get("files_read") == _FAKE_PARTIAL["files_read"], (
        f"外壳必须带内层 partial.files_read; partial={partial!r}"
    )
    assert "六个 notebook" in (sess.result or ""), (
        f"内层正文必须合并进外壳 result; result={(sess.result or '')[:120]!r}"
    )
    assert sess.state == "interrupted", (
        f"外壳 state 应保留内层真实 state=interrupted, 实际={sess.state!r}"
    )


async def test_read_agent_history_resolves_wrapper_to_inner(monkeypatch):
    """`read_agent_history(外壳)` 必须读内层消息, 不是空流水。"""
    outer_sid = await _run_bg_with_inner_suspend()

    from core.memory.session_db_standard import StandardSessionDB

    seen_ids = []

    def _get_session_row(self, sid):
        seen_ids.append(sid)
        return {"status": "interrupted", "parent_id": "parent_p01"} if sid == "inner_p01" else None

    def _count_messages(self, sid):
        return 2 if sid == "inner_p01" else 0

    def _get_messages(self, sid, limit=50, offset=0):
        if sid != "inner_p01":
            return []
        return [
            {"role": "assistant", "content": "inner-message: 6 章正文已产出"},
            {"role": "tool", "content": "[read_file] 12 files", "tool_data": {"tool_name": "read_file"}},
        ][-limit:]

    monkeypatch.setattr(StandardSessionDB, "get_session_row", _get_session_row)
    monkeypatch.setattr(StandardSessionDB, "count_messages", _count_messages)
    monkeypatch.setattr(StandardSessionDB, "get_messages", _get_messages)

    res = await _handle_read_agent_history({"session_id": outer_sid})
    assert res.get("ok") is True, f"read_agent_history 失败: {res!r}"
    data = res.get("data") or ""
    assert "inner-message" in data, (
        f"必须读到内层流水, 实际 data={data[:300]!r}"
    )
    assert "inner_p01" in seen_ids, (
        f"DB 查询必须解析到内层 id, 实际查询={seen_ids!r}"
    )
    _reset()
