"""回归守卫: BOT 大圈 P0 T1 —— 群投递 + 会话唤醒。

来源: 2026-10-31「BOT 大圈（群）P0 T1」任务。基础层（dispatch 钩子槽位 / store /
routing）已 commit，本守卫钉死 T1 的投递语义，防止后续改成"只落群流没人干活"：

  1. 钩子注册: `register()` 把 deliver 挂到 dispatch.set_dispatch_hook 上（幂等、
     可卸载），`dispatch.dispatch()` 真的把消息送到投递逻辑；
  2. 空闲会话 → 唤醒（起一轮新 ReAct，任务描述带群消息 + 账本上下文 +
     「不从头重做」硬约束），**不阻塞调用方线程**；
  3. 运行中的后台子代理（挂了 mailbox）→ mailbox.post 追加任务（TRIGGER），
     不走唤醒；
  4. 跑完结果写回群流（role=bot, from_sid=目标 sid）：成功写正文，失败写
     「⚠️ 未完成」+ 原因，群已删/唤醒异常都不炸投递线程；
  5. 同一会话不并发跑两轮唤醒 —— 唤醒期间的群消息排队，本轮收尾后接着跑。

红线（不许回退）：
  - 投递路径只做"分流 + 起任务"，不能在钩子里 await 整轮 ReAct（HTTP 请求会挂住）；
  - 唤醒失败必须写回群流（用户看得见），不能静默吞。
"""
import asyncio
import time

import pytest

from core.group import delivery as group_delivery
from core.group import dispatch as group_dispatch
from core.group import store as group_store
from core.group.routing import RouteDecision


# ═══════════════════════════════════════════════════════════════════
# 夹具：状态隔离 + 两个探针替身
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _clean_delivery_state():
    """每个用例清掉钩子 / 在飞唤醒 / 排队（模块级全局，防串场）。"""
    group_delivery.unregister()
    with group_delivery._lock:
        group_delivery._active_wakes.clear()
        group_delivery._wake_queue.clear()
    group_delivery._tasks.clear()
    yield
    group_delivery.unregister()
    with group_delivery._lock:
        group_delivery._active_wakes.clear()
        group_delivery._wake_queue.clear()
    group_delivery._tasks.clear()


@pytest.fixture
def gid():
    row = group_store.create_group("投递群", ["s-ada", "s-xg"], lead_sid="s-ada")
    return row["gid"]


def _idle(sid):
    return {"sid": sid, "state": "idle", "running": False, "has_mailbox": False}


def _running_mailbox(sid):
    return {"sid": sid, "state": "running", "running": True, "has_mailbox": True}


def _decision(*targets, mode="mention"):
    return RouteDecision(targets=list(targets), mode=mode)


def _user_msg(text, user_id=None):
    return {"role": "user", "text": text, "user_id": user_id}


def _bot_rows(gid):
    return [r for r in group_store.read_messages(gid) if r["role"] == "bot"]


# ═══════════════════════════════════════════════════════════════════
# (1) 钩子注册
# ═══════════════════════════════════════════════════════════════════

class TestHookRegistration:
    def test_register_installs_deliver(self):
        assert group_dispatch.get_dispatch_hook() is None
        fn = group_delivery.register()
        assert fn is group_delivery.deliver
        assert group_dispatch.get_dispatch_hook() is group_delivery.deliver
        assert group_delivery.is_registered() is True

    def test_register_is_idempotent(self):
        group_delivery.register()
        group_delivery.register()
        hook = group_dispatch.get_dispatch_hook()
        assert hook is group_delivery.deliver, (
            f"重复注册必须仍是同一个 deliver（不能包一层），实际 {hook!r}"
        )

    def test_unregister_restores_noop_slot(self):
        group_delivery.register()
        group_delivery.unregister()
        assert group_dispatch.get_dispatch_hook() is None
        # 卸载后 dispatch 回到 no-op，不抛
        group_dispatch.dispatch("g-missing", _decision("s-ada"), _user_msg("跑"))

    async def test_registered_hook_receives_dispatch(self, gid, monkeypatch):
        """dispatch.dispatch() 经注册后的钩子真的走到投递 + 唤醒 + 写回。"""
        monkeypatch.setattr(group_delivery, "_session_info", _idle)
        seen = []

        async def fake_wake(sid, task_text, user_id):
            seen.append((sid, task_text, user_id))
            return {"success": True, "output": "回归跑完了"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        group_delivery.register()

        group_dispatch.dispatch(gid, _decision("s-ada"), _user_msg("@ada 跑一遍回归"))
        assert await group_delivery.wait_wakes(2.0) is True

        assert seen and seen[0][0] == "s-ada"
        assert "跑一遍回归" in seen[0][1]
        rows = _bot_rows(gid)
        assert rows and rows[-1]["from_sid"] == "s-ada"
        assert rows[-1]["text"] == "回归跑完了"


# ═══════════════════════════════════════════════════════════════════
# (2) 空闲会话 → 唤醒
# ═══════════════════════════════════════════════════════════════════

class TestIdleWakeup:
    async def test_idle_session_is_woken_and_result_written_back(self, gid, monkeypatch):
        monkeypatch.setattr(group_delivery, "_session_info", _idle)
        calls = []

        async def fake_wake(sid, task_text, user_id):
            calls.append({"sid": sid, "task": task_text, "user_id": user_id})
            return {"success": True, "output": "分析报告已生成：/tmp/x.md"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)

        group_store.add_message(gid, "user", "@ada 出个报告", routed_to=["s-ada"], mode="mention")
        outcomes = group_delivery.deliver(gid, _decision("s-ada"), _user_msg("@ada 出个报告"))

        assert [o["action"] for o in outcomes] == ["wake"], outcomes
        assert await group_delivery.wait_wakes(2.0) is True
        assert len(calls) == 1 and calls[0]["sid"] == "s-ada"

        rows = _bot_rows(gid)
        assert len(rows) == 1
        assert rows[0]["from_sid"] == "s-ada"
        assert "分析报告已生成" in rows[0]["text"]

    async def test_deliver_does_not_block_on_wake(self, gid, monkeypatch):
        """钩子必须立即返回（唤醒丢后台），不能在投递里 await 整轮 ReAct。"""
        monkeypatch.setattr(group_delivery, "_session_info", _idle)
        release = asyncio.Event()
        started = []

        async def slow_wake(sid, task_text, user_id):
            started.append(sid)
            await release.wait()
            return {"success": True, "output": "慢活儿完事"}

        monkeypatch.setattr(group_delivery, "_default_wake", slow_wake)

        outcomes = group_delivery.deliver(gid, _decision("s-ada"), _user_msg("慢慢来"))
        assert [o["action"] for o in outcomes] == ["wake"]
        assert not _bot_rows(gid), "唤醒还没跑完就写了结果？投递必须是后台任务"

        release.set()
        assert await group_delivery.wait_wakes(2.0) is True
        assert started == ["s-ada"]
        assert _bot_rows(gid)[0]["text"] == "慢活儿完事"

    async def test_wake_failure_is_written_back(self, gid, monkeypatch):
        monkeypatch.setattr(group_delivery, "_session_info", _idle)

        async def boom(sid, task_text, user_id):
            raise RuntimeError("LLM 全挂")

        monkeypatch.setattr(group_delivery, "_default_wake", boom)
        group_delivery.deliver(gid, _decision("s-ada"), _user_msg("跑"))
        assert await group_delivery.wait_wakes(2.0) is True

        rows = _bot_rows(gid)
        assert len(rows) == 1
        assert rows[0]["text"].startswith("⚠️ 未完成")
        assert "LLM 全挂" in rows[0]["text"]

    async def test_failed_result_marks_unfinished(self, gid, monkeypatch):
        monkeypatch.setattr(group_delivery, "_session_info", _idle)

        async def fake_wake(sid, task_text, user_id):
            return {"success": False, "error": "读取不完整", "output": "读了一半"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        group_delivery.deliver(gid, _decision("s-ada"), _user_msg("跑"))
        assert await group_delivery.wait_wakes(2.0) is True

        text = _bot_rows(gid)[0]["text"]
        assert text.startswith("⚠️ 未完成")
        assert "读取不完整" in text and "读了一半" in text

    async def test_written_back_even_if_group_deleted(self, gid, monkeypatch):
        """群在唤醒期间被删 → 写回失败只记日志，不能让投递线程炸掉。"""
        monkeypatch.setattr(group_delivery, "_session_info", _idle)

        async def fake_wake(sid, task_text, user_id):
            group_store.delete_group(gid)
            return {"success": True, "output": "来不及了"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        group_delivery.deliver(gid, _decision("s-ada"), _user_msg("跑"))
        assert await group_delivery.wait_wakes(2.0) is True
        assert group_store.get_group(gid) is None


# ═══════════════════════════════════════════════════════════════════
# (3) 运行中的后台子代理 → mailbox 追加
# ═══════════════════════════════════════════════════════════════════

class TestRunningMailbox:
    def test_running_mailbox_session_gets_mailbox_post(self, gid, monkeypatch):
        monkeypatch.setattr(group_delivery, "_session_info", _running_mailbox)
        posts = []
        monkeypatch.setattr(
            group_delivery, "_post_to_mailbox",
            lambda sid, text: posts.append((sid, text)) or True,
        )
        woke = []

        async def fake_wake(sid, task_text, user_id):
            woke.append(sid)
            return {"success": True, "output": "不该走这条路"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)

        outcomes = group_delivery.deliver(gid, _decision("s-xg"), _user_msg("@xg 补个图"))
        assert [o["action"] for o in outcomes] == ["mailbox"], outcomes
        assert len(posts) == 1 and posts[0][0] == "s-xg"
        assert "补个图" in posts[0][1]
        assert woke == [], "运行中的子代理必须走 mailbox，不能另起一轮唤醒"
        assert _bot_rows(gid) == [], "mailbox 路径不写群流（结果由该子代理自己收尾）"

    def test_mailbox_post_touches_real_mailbox(self):
        """真 mailbox: 追加的是一条 kind=new_task 的 TRIGGER 消息（depth +1）。"""
        from core.multi_agent_v2.agents.subagent import mailbox as mb_mod

        sid = "s-realbox"
        try:
            mb = mb_mod.get_mailbox(sid)
            assert mb.depth == 0
            assert group_delivery._post_to_mailbox(sid, "群任务：补个图") is True
            assert mb.depth == 1
            msg = mb.peek()
            assert msg.kind == "new_task"
            assert msg.content == "群任务：补个图"
        finally:
            mb_mod.release_mailbox(sid)

    def test_mailbox_failure_falls_back_to_wake(self, gid, monkeypatch):
        monkeypatch.setattr(group_delivery, "_session_info", _running_mailbox)

        def broken_post(sid, text):
            raise RuntimeError("mailbox 挂了")

        monkeypatch.setattr(group_delivery, "_post_to_mailbox", broken_post)

        async def fake_wake(sid, task_text, user_id):
            return {"success": True, "output": "降级成功"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        outcomes = group_delivery.deliver(gid, _decision("s-xg"), _user_msg("跑"))
        assert [o["action"] for o in outcomes] == ["wake"], outcomes


# ═══════════════════════════════════════════════════════════════════
# (4) 任务描述：群消息 + 账本上下文 + 不从头重做
# ═══════════════════════════════════════════════════════════════════

class TestWakeTaskContext:
    def test_task_carries_message_and_ledger_context(self, monkeypatch):
        import core.memory.conversation_ledger as ledger

        monkeypatch.setattr(
            ledger, "recent",
            lambda user_id, limit=20, session_id="": [
                {"role": "user", "content": "先把第三章写完"},
                {"role": "assistant", "content": "第三章已写到 4k 字"},
            ],
        )
        text = group_delivery.build_wake_task(
            "g1", "s-ada", _user_msg("@ada 接着写第四章"), group={"name": "写书群"},
        )
        assert "写书群" in text and "gid=g1" in text
        assert "接着写第四章" in text
        assert "先把第三章写完" in text and "第三章已写到 4k 字" in text
        assert "不从头重做" in text and "只补缺的部分" in text

    def test_task_without_ledger_is_honest(self, monkeypatch):
        import core.memory.conversation_ledger as ledger

        monkeypatch.setattr(ledger, "recent", lambda *a, **k: [])
        text = group_delivery.build_wake_task("g1", "s-ada", _user_msg("跑"))
        assert "没有本会话的历史记录" in text
        assert "不从头重做" in text

    def test_ledger_read_failure_does_not_break_wake_task(self, monkeypatch):
        import core.memory.conversation_ledger as ledger

        def boom(*a, **k):
            raise RuntimeError("账本盘坏了")

        monkeypatch.setattr(ledger, "recent", boom)
        text = group_delivery.build_wake_task("g1", "s-ada", _user_msg("照常跑"))
        assert "照常跑" in text


# ═══════════════════════════════════════════════════════════════════
# (5) 同一会话串行：唤醒期间的群消息排队
# ═══════════════════════════════════════════════════════════════════

class TestSerializedWakes:
    async def test_second_message_queues_while_waking(self, gid, monkeypatch):
        monkeypatch.setattr(group_delivery, "_session_info", _idle)
        release = asyncio.Event()
        started = []

        async def slow_wake(sid, task_text, user_id):
            started.append(task_text)
            if len(started) == 1:
                await release.wait()
            return {"success": True, "output": f"第{len(started)}轮完成"}

        monkeypatch.setattr(group_delivery, "_default_wake", slow_wake)

        first = group_delivery.deliver(gid, _decision("s-ada"), _user_msg("第一条"))
        assert [o["action"] for o in first] == ["wake"]
        await asyncio.sleep(0)  # 让第一轮真正进入 slow_wake

        second = group_delivery.deliver(gid, _decision("s-ada"), _user_msg("第二条"))
        assert [o["action"] for o in second] == ["queued"], (
            f"同一会话在唤醒期间必须排队，实际 {second}"
        )

        release.set()
        assert await group_delivery.wait_wakes(3.0) is True

        assert len(started) == 2, "排队消息应在本轮收尾后合成一轮接着跑"
        assert "第一条" in started[0] and "第二条" in started[1]
        rows = _bot_rows(gid)
        assert len(rows) == 2
        assert all(r["from_sid"] == "s-ada" for r in rows)


# ═══════════════════════════════════════════════════════════════════
# (6) 目标处理：去重 / 空目标 / 多目标
# ═══════════════════════════════════════════════════════════════════

class TestTargets:
    def test_no_targets_is_noop(self, gid, monkeypatch):
        monkeypatch.setattr(group_delivery, "_session_info", _idle)
        assert group_delivery.deliver(gid, _decision(mode="none"), _user_msg("没人")) == []
        assert _bot_rows(gid) == []

    async def test_duplicate_targets_deduped(self, gid, monkeypatch):
        monkeypatch.setattr(group_delivery, "_session_info", _idle)
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append(sid)
            return {"success": True, "output": "ok"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        outcomes = group_delivery.deliver(
            gid, _decision("s-ada", "s-ada", "s-xg", mode="all"), _user_msg("@all 各自报告"),
        )
        assert [o["sid"] for o in outcomes] == ["s-ada", "s-xg"]
        assert await group_delivery.wait_wakes(2.0) is True
        assert sorted(woken) == ["s-ada", "s-xg"]
        assert len(_bot_rows(gid)) == 2


# ═══════════════════════════════════════════════════════════════════
# (7) 路由端到端：POST /groups/{gid}/messages → 钩子 → 唤醒 → 写回
# ═══════════════════════════════════════════════════════════════════

class TestRouteIntegration:
    def test_post_group_message_triggers_delivery(self, gid, monkeypatch):
        """真实 FastAPI 路由（同步 def → 线程池）走通投递：不阻塞、真的派活、写回。"""
        fastapi_testclient = pytest.importorskip("fastapi.testclient")
        from fastapi import FastAPI

        from api.routes.group import router as group_router

        monkeypatch.setattr(group_delivery, "_session_info", _idle)
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append((sid, task_text))
            return {"success": True, "output": "路由触发的回话"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        group_delivery.register()

        app = FastAPI()
        app.include_router(group_router)
        client = fastapi_testclient.TestClient(app)

        resp = client.post(f"/api/groups/{gid}/messages", json={"text": "@s-xg 出报告"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["targets"] == ["s-xg"]

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not _bot_rows(gid):
            time.sleep(0.05)

        assert woken and woken[0][0] == "s-xg"
        rows = _bot_rows(gid)
        assert rows and rows[0]["text"] == "路由触发的回话"
        assert rows[0]["from_sid"] == "s-xg"
