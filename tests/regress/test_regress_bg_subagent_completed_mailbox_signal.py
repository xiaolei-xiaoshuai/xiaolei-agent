"""回归: 后台子代理终态 mailbox 完成信号 — wait_agent 只知道"有动静", 分不清"子代理已完成"。

根因: spawn._bg_run 收尾只把 session.state 写进 SessionManager + release_mailbox 把
mailbox 整个 drain 掉, mailbox 里没有任何"终态"消息 → 主代理 wait_agent 命中的只有
followup/interrupt 之类的动静, 无法区分"子代理已完成" vs "仅有人插了句话"; 而 mailbox
一旦 release, 在途 waiter 查 `_mailboxes.get(sid)` 是 None, 只会把已收尾子代理算"一直没动"。

修复位置:
  core/multi_agent_v2/agents/subagent/spawn.py — _bg_run 的 finally 内 (release_mailbox
    **之前**) enqueue InterAgentMessage(kind="completed" | "error"),
    author_session = 子代理 sid, content 带终态词 + session_id + 结果摘要;
    wait_agent 摘要行追加 signal=<kind>。
  core/multi_agent_v2/agents/subagent/mailbox.py —
    MailboxHit(str): wait_mailbox_update 命中条目, 本身仍是 sid 字符串 (向后兼容
      `sid in hit` / `hit == []` / 拼接), 额外带 .kind = 该 mailbox 最近一条消息的 kind;
    release_mailbox: drain 前把最后一条消息 kind 记进 _released_state (在途 waiter 不再
      把已收尾子代理误报成"一直没动");
    wait_mailbox_update: 命中条目带 kind; 已 release 但留有终态 kind 的 sid 也算命中。

守卫目标 (hermetic: conftest 把状态目录指到 tmp, 不碰生产 ~/.xiaolei/, 不打外网):
  1) mock spawn_subagent → _bg_run 收尾成功路径 (result["success"]=True) → enqueue 被调,
     子代理 mailbox 收到 kind="completed" 消息 (content 含 "completed" + session_id + 摘要)
  2) 失败路径 (result["success"]=False) → 写 kind="error"
  3) wait_mailbox_update 命中条目带 state 提示 (.kind), 经 spawn.wait_agent 摘要能看出
     signal=completed (区分"已完成" vs 仅 "message" 动静); release 后仍能报出终态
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
from core.multi_agent_v2.agents.subagent.mailbox import DeliveryMode, InterAgentMessage


def _reset():
    """清 mailbox 全局注册表, 防跨测试泄漏 (对齐 test_regress_wait_agent_mailbox_wakeup)。"""
    mb_mod._mailboxes.clear()


class _EnqueueSpy:
    """记录 Mailbox.enqueue 收到的全部消息 (release_mailbox 会 drain, 只能从写入侧取证)。"""

    def __init__(self):
        self.messages = []

    def __enter__(self):
        self._orig = mb_mod.Mailbox.enqueue

        def _spy(mbox, msg, mode=DeliveryMode.QUEUE_ONLY):
            self.messages.append(msg)
            return self._orig(mbox, msg, mode)

        self._patch = patch.object(mb_mod.Mailbox, "enqueue", _spy)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        return False

    def for_sid(self, sid):
        return [m for m in self.messages if m.author_session == sid]


async def _run_bg(success: bool, output: str = "子代理产物已生成"):
    """跑 spawn_background 的 _bg_run 收尾 (spawn_subagent 被 mock), 返回 (sid, spy)。"""
    _reset()
    fake_result = {
        "success": success,
        "output": output if success else "",
        "error": "" if success else "子代理执行炸了",
    }
    with patch.object(spawn_mod, "spawn_subagent", AsyncMock(return_value=fake_result)), \
            _EnqueueSpy() as spy:
        sid = await spawn_mod.spawn_background(
            task_description="后台探查任务",
            parent_id="parent_e2e_sid",
        )
        # _bg_run 是 ensure_future 出去的: 轮询等它收尾 (mailbox release = 终态信号已发)
        for _ in range(300):
            await asyncio.sleep(0.01)
            if sid not in mb_mod._mailboxes:
                break
        else:
            raise AssertionError("_bg_run 未在 3s 内收尾 (release_mailbox 未执行)")
    return sid, spy


# ═══════════════════════════════════════════════════════════════════
# (1) 成功路径 → kind="completed"
# ═══════════════════════════════════════════════════════════════════
async def test_bg_run_success_enqueues_completed_message():
    """result["success"]=True → _bg_run 在 release_mailbox 之前 enqueue 一条
    kind="completed" 消息 (author_session=子代理 sid, content 带 completed + session_id + 摘要)。"""
    sid, spy = await _run_bg(success=True, output="报告已写入 /tmp/none.html")
    msgs = spy.for_sid(sid)
    completed = [m for m in msgs if getattr(m, "kind", "") == "completed"]
    assert completed, (
        f"成功路径应 enqueue kind='completed' 消息 (author_session={sid}), "
        f"实际入队: [(m.author_session, m.kind) for m in msgs] = "
        f"{[(m.author_session, m.kind) for m in msgs]}"
    )
    msg = completed[-1]
    assert msg.author_session == sid, "author_session 必须是子代理自己的 sid"
    assert "completed" in msg.content, f"content 必须带 completed 词: {msg.content!r}"
    assert sid in msg.content, f"content 必须带 session_id: {msg.content!r}"
    assert "报告已写入" in msg.content, f"content 必须带结果摘要: {msg.content!r}"
    _reset()


# ═══════════════════════════════════════════════════════════════════
# (2) 失败路径 → kind="error"
# ═══════════════════════════════════════════════════════════════════
async def test_bg_run_failure_enqueues_error_message():
    """result["success"]=False → enqueue kind="error" (区分已完成 vs 出错),
    content 仍带 session_id 供 wait_agent 定位。"""
    sid, spy = await _run_bg(success=False)
    msgs = spy.for_sid(sid)
    errors = [m for m in msgs if getattr(m, "kind", "") == "error"]
    assert errors, (
        f"失败路径应 enqueue kind='error' 消息 (author_session={sid}), "
        f"实际入队: {[(m.author_session, m.kind) for m in msgs]}"
    )
    msg = errors[-1]
    assert msg.author_session == sid
    assert sid in msg.content, f"content 必须带 session_id: {msg.content!r}"
    assert not [m for m in msgs if getattr(m, "kind", "") == "completed"], (
        "失败路径不得写 completed"
    )
    _reset()


# ═══════════════════════════════════════════════════════════════════
# (3) wait_mailbox_update 命中条目带 kind → 摘要能区分 completed
# ═══════════════════════════════════════════════════════════════════
async def test_wait_mailbox_update_hit_carries_completed_state():
    """命中条目带 .kind 提示 + spawn.wait_agent 摘要带 signal=completed;
    mailbox release 后 (在途 waiter 视角) 仍能报出终态, 不被算成'一直没动'。"""
    _reset()
    sid = "ee" + "e" * 30
    mb = mb_mod.get_mailbox(sid)
    mb.enqueue(
        InterAgentMessage(
            author_session=sid,
            content=f"completed: session_id={sid} | 子代理产物已生成",
            kind="completed",
        ),
        mode=DeliveryMode.TRIGGER,
    )

    hit, timed_out = await mb_mod.wait_mailbox_update([sid], timeout=5)
    assert sid in hit, f"enqueue 后应命中该 sid: hit={hit}"
    assert sid not in timed_out
    kind = getattr(hit[0], "kind", "")
    assert kind == "completed", (
        f"命中条目必须带 state 提示 (.kind=completed), 实际 {kind!r} — "
        "没有它, wait_agent 只能说'有动静', 分不清子代理是否已完成"
    )
    # 摘要层: 经 spawn.wait_agent 拼出的输出要能看出 completed
    out = await spawn_mod.wait_agent(timeout_min=0, timeout_max=1)
    assert out["success"] is True
    assert "signal=completed" in out["output"], (
        f"wait_agent 摘要应带 signal=completed: {out['output']!r}"
    )

    # release 之后 (子代理已收尾, mailbox 已被 drain+移除): 在途 waiter 仍应报终态,
    # 而不是"一直没动"
    mb_mod.release_mailbox(sid)
    hit2, timed_out2 = await mb_mod.wait_mailbox_update([sid], timeout=0.5)
    assert sid in hit2, f"已收尾子代理不应被算成 timed_out: hit={hit2}, timed_out={timed_out2}"
    assert getattr(hit2[0], "kind", "") == "completed", (
        f"release 后命中条目仍须报终态 completed, 实际 {getattr(hit2[0], 'kind', '')!r}"
    )
    _reset()
