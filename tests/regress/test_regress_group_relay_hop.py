"""回归守卫: BOT 大圈 T4 —— 群内 bot 接力（hop 上限 + 回声抑制）+ auto_chat 自讨论。

来源: 2026-11-01 用户现场「不 @ 时 bot 之间也能自己讨论、接力」缺口
（E2E 实测：无 @「说说你们俩的看法」只有 lead 回话，未接力第二家）。

行为面（钉死语义，防回退）：
  1. 接力路由：bot 回话正文 @ 了另一群成员 → 写回群流后自动起一轮给被 @ 成员续写；
     hop 深度记在 bot 行 meta.relay_depth（1 起算，旧行缺省 0）。
  2. hop 上限：relay_depth 超 XIAOLEI_GROUP_RELAY_HOPS（默认 2，env 可调）→
     终止接力，群流追加一行说明（不起新轮）。
  3. 回声抑制：回复 @ 自己 或 @ 上一说话人 不算接力（不续写）。
  4. auto_chat：群定义开 auto_chat 时，用户每条无 @ 消息 → lead 与轮转的下一位
     成员各唤醒一次（回复正文即交付，群聊对话口径，不写文件）。
  5. auto_chat 默认关：旧群定义（无 auto_chat 键）零影响（路由行为与 P0 一致）。

红线（不许回退）：
  - 接力 / auto_chat 都不阻塞投递线程（起轮走后台任务）；
  - 群删 / 解析器没装 / 解析抛异常 → 静默，不炸写回；
  - 旧行（无 meta）按 relay_depth=0 处理，向后兼容。
"""
import os
from pathlib import Path

# hermetic: 群持久化走 state_dir（XIAOLEI_STATE_DIR 覆盖即时生效）
os.environ.setdefault("XIAOLEI_STATE_DIR", str(Path(__file__).parent / "_state_group_relay"))

import asyncio

import pytest

from core.group import delivery as group_delivery
from core.group import routing as group_routing
from core.group import store as group_store
from core.group.routing import Group, RouteDecision, relay_depth_of, relay_hop_cap, relay_targets


# ═══════════════════════════════════════════════════════════════════
# 夹具
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _clean_relay_state():
    """每个用例清掉钩子 / 在飞唤醒 / 排队 / 解析器（模块级全局，防串场）。"""
    group_delivery.unregister()
    group_delivery.set_relay_analyzer(None)
    with group_delivery._lock:
        group_delivery._active_wakes.clear()
        group_delivery._wake_queue.clear()
    group_delivery._tasks.clear()
    yield
    group_delivery.unregister()
    group_delivery.set_relay_analyzer(None)
    with group_delivery._lock:
        group_delivery._active_wakes.clear()
        group_delivery._wake_queue.clear()
    group_delivery._tasks.clear()


@pytest.fixture
def relay_group():
    """三人群（ada lead / adams / xg），开 auto_chat。"""
    row = group_store.create_group(
        "接力群",
        ["s-ada", "s-adams", "s-xg"],
        lead_sid="s-ada",
        member_names={"s-ada": "ada", "s-adams": "adams", "s-xg": "xiaogou"},
        auto_chat=True,
    )
    return row


@pytest.fixture
def old_group():
    """旧群定义（无 auto_chat 键）—— 向后兼容零影响。"""
    row = group_store.create_group(
        "旧群",
        ["s-ada", "s-xg"],
        lead_sid="s-ada",
        member_names={"s-ada": "ada", "s-xg": "xiaogou"},
    )
    return row


def _g(group):
    return Group(
        gid=group["gid"],
        name=group["name"],
        member_sids=group["member_sids"],
        lead_sid=group.get("lead_sid"),
        members=[{"id": s, "name": (group.get("member_names") or {}).get(s, s)} for s in group["member_sids"]],
        auto_chat=bool(group.get("auto_chat", False)),
    )


def _decision(*targets, mode="lead"):
    return RouteDecision(targets=list(targets), mode=mode)


def _user_msg(text, user_id=None, **kw):
    m = {"role": "user", "text": text, "user_id": user_id}
    m.update(kw)
    return m


def _bot_rows(gid):
    return [r for r in group_store.read_messages(gid) if r.get("role") == "bot"]


def _relay_analyzer_for(g):
    """api.routes.group.analyze_relay（纯 routing 层，直接调）。"""
    def _analyze(gid, sender_sid, bot_row):
        from api.routes import group as grp
        return grp.analyze_relay(gid, sender_sid, bot_row)
    return _analyze


# ═══════════════════════════════════════════════════════════════════
# (1) 纯函数：relay_targets / relay_depth_of / relay_hop_cap
# ═══════════════════════════════════════════════════════════════════

class TestRelayPureFunctions:
    def test_relay_targets_picks_mentioned_other_member(self, relay_group):
        g = _g(relay_group)
        # ada 的回话 @ 了 adams → 目标 = adams（@ 前须是空白/行首/开括号，中文逗号不算边界）
        assert relay_targets(g, "我的看法完了， @adams 你怎么看", "s-ada") == ["s-adams"]

    def test_relay_targets_echo_self_suppressed(self, relay_group):
        g = _g(relay_group)
        # ada 回话 @ 了自己（s-ada）→ 不算接力
        assert relay_targets(g, "我再 @ada 确认一下", "s-ada") == []

    def test_relay_targets_echo_prev_speaker_suppressed(self, relay_group):
        g = _g(relay_group)
        # 上一说话人是 adams，ada 回话 @ adams（上一说话人）→ 不算接力
        assert relay_targets(g, "再 @adams 补充", "s-ada", prev_speaker_sid="s-adams") == []

    def test_relay_targets_all_sentinel_suppressed(self, relay_group):
        g = _g(relay_group)
        # @all 扇出哨兵不算接力
        assert relay_targets(g, "@all 都看看", "s-ada") == []

    def test_relay_targets_multi_mention_deduped_ordered(self, relay_group):
        g = _g(relay_group)
        assert relay_targets(g, "@adams @xiaogou 接着聊", "s-ada") == ["s-adams", "s-xg"]

    def test_relay_targets_removed_member_ignored(self):
        g = Group(gid="g", name="g", member_sids=["s-ada", "s-xg"],
                  lead_sid="s-ada",
                  members=[{"id": "s-ada", "name": "ada"},
                           {"id": "s-xg", "name": "xiaogou"},
                           {"id": "s-gone", "name": "gone"}])
        # @ 了不在 member_sids 的 sid → 忽略（同 P0 被移除的 @ 忽略）
        assert relay_targets(g, "@gone @xiaogou 看", "s-ada") == ["s-xg"]

    def test_relay_depth_of_missing_meta_is_zero(self):
        assert relay_depth_of({"text": "x"}) == 0
        assert relay_depth_of({"meta": {}}) == 0
        assert relay_depth_of({"meta": {"relay_depth": 3}}) == 3
        assert relay_depth_of({"meta": {"relay_depth": "x"}}) == 0

    def test_relay_hop_cap_default_two(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_GROUP_RELAY_HOPS", raising=False)
        assert relay_hop_cap() == 2

    def test_relay_hop_cap_env_override(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_GROUP_RELAY_HOPS", "5")
        assert relay_hop_cap() == 5
        monkeypatch.setenv("XIAOLEI_GROUP_RELAY_HOPS", "0")
        assert relay_hop_cap() == 0
        monkeypatch.setenv("XIAOLEI_GROUP_RELAY_HOPS", "-3")
        assert relay_hop_cap() == 0


# ═══════════════════════════════════════════════════════════════════
# (2) store：auto_chat 字段 + 向后兼容 + 轮转
# ═══════════════════════════════════════════════════════════════════

class TestStoreAutoChat:
    def test_create_group_persists_auto_chat(self, relay_group):
        assert group_store.get_group(relay_group["gid"])["auto_chat"] is True
        assert _g(relay_group).auto_chat is True

    def test_old_group_defaults_auto_chat_false(self, old_group):
        row = group_store.get_group(old_group["gid"])
        # 旧群定义未传 auto_chat → 默认 False（向后兼容）
        assert row.get("auto_chat") is False
        assert _g(old_group).auto_chat is False

    def test_group_of_missing_key_defaults_false(self, old_group, monkeypatch):
        """直接构造无 auto_chat 键的群定义行 → group_of 读出来 False。"""
        row = group_store.get_group(old_group["gid"])
        del row["auto_chat"]
        g = group_store.group_of(old_group["gid"])
        assert g.auto_chat is False

    def test_next_autochat_speaker_rotates_after_last_bot(self, relay_group):
        gid = relay_group["gid"]
        group_store.add_message(gid, "user", "说说看法", mode="lead")
        group_store.add_message(gid, "bot", "ada 的观点", from_sid="s-ada")
        group_store.add_message(gid, "user", "再说说", mode="lead")
        group_store.add_message(gid, "bot", "adams 的观点", from_sid="s-adams")
        # 最近 bot 说话人 = adams（索引 1）→ 下一位 = xg（索引 2）
        assert group_store.next_autochat_speaker(gid, "s-ada") == "s-xg"

    def test_next_autochat_speaker_no_bot_yet_starts_after_lead(self, relay_group):
        gid = relay_group["gid"]
        group_store.add_message(gid, "user", "第一条", mode="lead")
        # 没有 bot 发言过 → 从 lead（ada，索引 0）的下一位 = adams
        assert group_store.next_autochat_speaker(gid, "s-ada") == "s-adams"

    def test_next_autochat_speaker_user_messages_do_not_rotate(self, relay_group):
        gid = relay_group["gid"]
        group_store.add_message(gid, "user", "u1", mode="lead")
        group_store.add_message(gid, "user", "u2", mode="lead")
        group_store.add_message(gid, "user", "u3", mode="lead")
        # user 消息不参与轮转 → 仍从 lead 下一位
        assert group_store.next_autochat_speaker(gid, "s-ada") == "s-adams"

    def test_next_autochat_speaker_single_member_none(self):
        row = group_store.create_group("单人群", ["s-ada"], lead_sid="s-ada")
        gid = row["gid"]
        group_store.add_message(gid, "user", "hi")
        assert group_store.next_autochat_speaker(gid, "s-ada") is None

    def test_add_message_meta_optional_backward_compat(self, relay_group):
        gid = relay_group["gid"]
        row = group_store.add_message(gid, "bot", "x", from_sid="s-ada")
        assert "meta" not in row  # 不传 meta → 行里没有 meta 键（旧 schema）
        row2 = group_store.add_message(gid, "bot", "y", from_sid="s-ada",
                                       meta={"relay_depth": 1})
        assert row2["meta"]["relay_depth"] == 1


# ═══════════════════════════════════════════════════════════════════
# (3) delivery：接力路由 + hop 上限 + 回声抑制（端到端起轮）
# ═══════════════════════════════════════════════════════════════════

class TestRelayRouting:
    async def test_bot_reply_mentioning_other_triggers_relay_wake(self, relay_group, monkeypatch):
        """lead 回话 @ 了另一成员 → 写回群流后自动起一轮给被 @ 成员。"""
        gid = relay_group["gid"]
        group_delivery.register()
        group_delivery.set_relay_analyzer(_relay_analyzer_for(relay_group))
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append((sid, task_text))
            return {"success": True, "output": f"{sid} 的观点"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        # 用户消息 → lead(ada) 唤醒；ada 回话 @ adams
        group_store.add_message(gid, "user", "说说看法", mode="lead")
        group_delivery.deliver(gid, _decision("s-ada", mode="lead"), _user_msg("说说看法"))
        await group_delivery.wait_wakes(3.0)

        # ada 的回话写回群流，正文 @ adams
        ada_reply = group_store.add_message(
            gid, "bot", "我认为 A 方案好， @adams 你怎么看", from_sid="s-ada",
        )
        # 触发接力（模拟 ada 那轮收尾时的 _try_relay）
        group_delivery._try_relay(gid, "s-ada", ada_reply)
        await group_delivery.wait_wakes(3.0)

        # 被 @ 的 adams 被唤醒
        assert any(w[0] == "s-adams" for w in woken), f"adams 应被接力唤醒: {woken}"
        adams_task = [w[1] for w in woken if w[0] == "s-adams"][0]
        assert "@adams" in adams_task or "adams" in adams_task
        # adams 的回话写回群流带 relay_depth meta
        rows = [r for r in _bot_rows(gid) if r.get("from_sid") == "s-adams"]
        assert rows, "adams 回话应写回群流"
        assert rows[-1]["meta"]["relay_depth"] == 1

    async def test_relay_depth_recorded_in_meta(self, relay_group, monkeypatch):
        gid = relay_group["gid"]
        group_delivery.register()
        group_delivery.set_relay_analyzer(_relay_analyzer_for(relay_group))
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append((sid, task_text))
            return {"success": True, "output": "观点"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        # 第一跳：ada → @ adams（depth=1）。注意：relay_targets 需要 @ 前是
        # 行首/空白/开括号（P0 mentions 边界口径，中文逗号不算），故用空格分隔。
        reply1 = group_store.add_message(gid, "bot", " @adams 接着", from_sid="s-ada")
        group_delivery._try_relay(gid, "s-ada", reply1)
        await group_delivery.wait_wakes(3.0)
        adams_rows = [r for r in _bot_rows(gid) if r.get("from_sid") == "s-adams"]
        # adams 的唤醒轮写回了一行观点 + 接力目标行（depth 记账）
        adams_row = adams_rows[-1]
        assert adams_row["meta"]["relay_depth"] == 1

        # 第二跳：adams 回话 @ xg（depth=2）
        reply2 = group_store.add_message(
            gid, "bot", " @xiaogou 继续", from_sid="s-adams",
            meta={"relay_depth": 1},
        )
        group_delivery._try_relay(gid, "s-adams", reply2)
        await group_delivery.wait_wakes(3.0)
        xg_rows = [r for r in _bot_rows(gid) if r.get("from_sid") == "s-xg"]
        xg_row = xg_rows[-1]
        assert xg_row["meta"]["relay_depth"] == 2

    async def test_hop_cap_terminates_relay(self, relay_group, monkeypatch):
        """relay_depth 超 XIAOLEI_GROUP_RELAY_HOPS（默认 2）→ 终止，追加说明行。"""
        gid = relay_group["gid"]
        monkeypatch.setenv("XIAOLEI_GROUP_RELAY_HOPS", "2")
        group_delivery.register()
        group_delivery.set_relay_analyzer(_relay_analyzer_for(relay_group))
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append((sid, task_text))
            return {"success": True, "output": "观点"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        before = len(_bot_rows(gid))
        # xg 在第 2 跳（depth=2）@ adams；adams 已是 prev_speaker 但 @ adams 不算回声，
        # 但深度 +1 = 3 > cap 2 → 终止。
        reply = group_store.add_message(
            gid, "bot", "@adams 再聊聊", from_sid="s-xg",
            meta={"relay_depth": 2},
        )
        group_delivery._try_relay(gid, "s-xg", reply)
        await group_delivery.wait_wakes(3.0)

        # 不出现第 3 跳（adams 未被新唤醒）
        adams_woken = [w for w in woken if w[0] == "s-adams"]
        assert not adams_woken, "深度超限时不应起新轮"
        # 追加了终止说明行
        new_rows = _bot_rows(gid)[before:]
        assert any("接力已达上限" in r.get("text", "") for r in new_rows), (
            f"超限时应有终止说明行: {new_rows}"
        )

    async def test_echo_self_no_relay(self, relay_group, monkeypatch):
        """回话 @ 自己不算接力。"""
        gid = relay_group["gid"]
        group_delivery.register()
        group_delivery.set_relay_analyzer(_relay_analyzer_for(relay_group))
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append(sid)
            return {"success": True, "output": "ok"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        reply = group_store.add_message(gid, "bot", "@ada 我再想想", from_sid="s-ada")
        group_delivery._try_relay(gid, "s-ada", reply)
        await group_delivery.wait_wakes(3.0)
        assert woken == [], "回话 @ 自己不算接力"

    async def test_echo_prev_speaker_no_relay(self, relay_group, monkeypatch):
        """回话 @ 上一说话人不算接力。"""
        gid = relay_group["gid"]
        group_delivery.register()
        group_delivery.set_relay_analyzer(_relay_analyzer_for(relay_group))
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append(sid)
            return {"success": True, "output": "ok"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        # adams 刚说过话（prev_speaker）
        group_store.add_message(gid, "bot", "adams 的观点", from_sid="s-adams")
        # ada 回话 @ adams（上一说话人）→ 回声抑制。
        # 注意：xg 的 @adams 不是 prev（prev=adams 本身），但 adams 是 ada 的
        # 上一说话人，故整体不算接力。
        reply = group_store.add_message(gid, "bot", " @adams 补充", from_sid="s-ada")
        group_delivery._try_relay(gid, "s-ada", reply)
        await group_delivery.wait_wakes(3.0)
        assert woken == [], "回话 @ 上一说话人不算接力"

    async def test_relay_analyzer_not_installed_is_noop(self, relay_group, monkeypatch):
        """解析器没装 → _try_relay 静默（不炸写回）。"""
        gid = relay_group["gid"]
        group_delivery.register()
        group_delivery.set_relay_analyzer(None)
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append(sid)
            return {"success": True, "output": "ok"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        reply = group_store.add_message(gid, "bot", "@adams 接着", from_sid="s-ada")
        # 不抛、不起轮
        group_delivery._try_relay(gid, "s-ada", reply)
        assert woken == []

    async def test_relay_group_deleted_is_silent(self, relay_group, monkeypatch):
        """群没了 → _try_relay 静默。"""
        gid = relay_group["gid"]
        group_delivery.register()
        group_delivery.set_relay_analyzer(_relay_analyzer_for(relay_group))
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append(sid)
            return {"success": True, "output": "ok"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        reply = group_store.add_message(gid, "bot", "@adams 接着", from_sid="s-ada")
        group_store.delete_group(gid)
        # 不抛
        group_delivery._try_relay(gid, "s-ada", reply)
        assert woken == []

    async def test_queued_relay_keeps_relay_meta_on_drain(self, relay_group, monkeypatch):
        """2026-11-01 现场回归：接力目标会话 busy 时排队，_wake_queue 旧 3 元组把
        (relay_depth, source) 丢了 → drain 合并后写回行 meta 空白，relay 记账断链。
        修法后：drain 合并保留 relay 元数据（depth 取 max、source 优先 relay）。"""
        gid = relay_group["gid"]
        group_delivery.register()
        group_delivery.set_relay_analyzer(_relay_analyzer_for(relay_group))
        sid = "s-adams"
        calls = []

        async def fake_wake(sid, task_text, user_id):
            calls.append(task_text)
            if len(calls) == 1:
                # 此刻在第一轮 _wake_and_write_back 里（_active_wakes 占着）→ 新接力入队
                assert group_delivery._start_wake(
                    gid, sid, "接力任务：接着讨论", relay_depth=1, source="relay"
                ) == "queued"
            return {"success": True, "output": f"观点{len(calls)}"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        assert group_delivery._start_wake(gid, sid, "普通群消息：说说看法") == "wake"
        await group_delivery.wait_wakes(5.0)

        rows = [r for r in _bot_rows(gid) if r.get("from_sid") == sid]
        assert len(rows) == 2, (
            f"排队 1 条 + drain 1 轮 = 2 行, 实际 {len(rows)}: {[r.get('text') for r in rows]}"
        )
        # drain 合并出的 relay 行必须带 relay 记账 meta（回归点：丢元数据时 meta=None）
        assert rows[1]["meta"] == {"source": "relay", "relay_depth": 1}, f"meta={rows[1].get('meta')}"


# ═══════════════════════════════════════════════════════════════════
# (4) auto_chat：轮转 + 默认关（旧群零影响）
# ═══════════════════════════════════════════════════════════════════

class TestAutoChat:
    async def test_no_mention_wakes_lead_and_rotating_member(self, relay_group, monkeypatch):
        """开 auto_chat 的群，无 @ 消息 → lead + 轮转下一位各唤醒一次。"""
        gid = relay_group["gid"]
        group_delivery.register()
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append((sid, task_text))
            return {"success": True, "output": f"{sid} 观点"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        # 无 @ 消息（lead 路由）+ auto_chat 开关透传
        outcomes = group_delivery.deliver(
            gid, _decision("s-ada", mode="lead"),
            _user_msg("说说你们俩的看法", auto_chat=True),
        )
        assert await group_delivery.wait_wakes(3.0) is True

        sids = [w[0] for w in woken]
        assert "s-ada" in sids, "lead 应被唤醒"
        assert "s-adams" in sids, "轮转下一位应被唤醒"
        # auto_chat 的那一条带标记
        auto_outcomes = [o for o in outcomes if o.get("auto_chat")]
        assert auto_outcomes, "auto_chat 处置结果应有标记"

        # 群聊对话口径：auto_chat 任务正文不得要求写文件
        auto_task = [w[1] for w in woken if w[0] == "s-adams"][0]
        assert "自讨论" in auto_task or "auto_chat" in auto_task or "观点" in auto_task

    async def test_auto_chat_default_off_old_group_zero_impact(self, old_group, monkeypatch):
        """旧群（auto_chat=False）无 @ 消息 → 只唤醒 lead，不起第二位。"""
        gid = old_group["gid"]
        group_delivery.register()
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append(sid)
            return {"success": True, "output": "观点"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        # 旧群 auto_chat 关：dispatch 不会带 auto_chat 标记（P0 行为）
        outcomes = group_delivery.deliver(
            gid, _decision("s-ada", mode="lead"),
            _user_msg("说说看法"),
        )
        assert await group_delivery.wait_wakes(3.0) is True
        assert [o["sid"] for o in outcomes] == ["s-ada"], (
            "旧群定义 auto_chat 默认关 → 只 lead 单点，零影响"
        )
        assert "s-xg" not in [w for w in woken]

    async def test_auto_chat_mention_does_not_rotate(self, relay_group, monkeypatch):
        """有显式 @ 的消息（mode=mention）不触发自讨论轮转。"""
        gid = relay_group["gid"]
        group_delivery.register()
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append(sid)
            return {"success": True, "output": "观点"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        # 用户显式 @ adams（mention 模式）→ 只唤醒 adams，不起 auto_chat 轮
        outcomes = group_delivery.deliver(
            gid, _decision("s-adams", mode="mention"),
            _user_msg("@adams 说你的", auto_chat=True),
        )
        assert await group_delivery.wait_wakes(3.0) is True
        sids = [o["sid"] for o in outcomes]
        assert sids == ["s-adams"], "mention 模式不起 auto_chat 轮转"


# ═══════════════════════════════════════════════════════════════════
# (5) build_relay_task / build_autochat_task 拼接体（群聊对话口径）
# ═══════════════════════════════════════════════════════════════════

class TaskBuilders:
    def test_relay_task_carry_sender_and_constraints(self, monkeypatch):
        import core.memory.conversation_ledger as ledger
        monkeypatch.setattr(ledger, "recent", lambda *a, **k: [])
        text = group_delivery.build_relay_task(
            "g1", "s-adams", "我认为 A 好，@adams 你怎么看",
            sender_sid="s-ada", relay_depth=1, hop_cap=2,
        )
        assert "s-ada" in text and "s-adams" in text
        assert "@adams 你怎么看" in text
        assert "不从头重做" in text
        assert "群聊对话口径" in text  # 硬约束第 4 条

    def test_relay_task_cap_exceeded_appends_note(self, monkeypatch):
        import core.memory.conversation_ledger as ledger
        monkeypatch.setattr(ledger, "recent", lambda *a, **k: [])
        text = group_delivery.build_relay_task(
            "g1", "s-adams", "@adams 再聊",
            sender_sid="s-xg", relay_depth=3, hop_cap=2,
        )
        assert "接力上限" in text
        assert "不再 @ 其他成员" in text

    def test_autochat_task_marks_as_second_opinion(self, monkeypatch):
        import core.memory.conversation_ledger as ledger
        monkeypatch.setattr(ledger, "recent", lambda *a, **k: [])
        text = group_delivery.build_autochat_task(
            "g1", "s-adams", {"text": "说说你们俩的看法"},
            group={"name": "接力群"}, lead_sid="s-ada",
        )
        assert "s-adams" in text and "说说你们俩的看法" in text
        assert "不从头重做" in text
        assert "群聊对话口径" in text


# ═══════════════════════════════════════════════════════════════════
# (6) API 路由：create_group auto_chat + analyze_relay + results 收尾
# ═══════════════════════════════════════════════════════════════════

class TestApiRelay:
    def test_create_group_persists_auto_chat(self, relay_group):
        from api.routes.group import GroupReq
        # 重新用 API 建群验证字段透传
        row = group_store.create_group("api群", ["s-a", "s-b"], auto_chat=True)
        assert row["auto_chat"] is True

    def test_analyze_relay_returns_targets_with_depth(self, relay_group):
        from api.routes.group import analyze_relay
        gid = relay_group["gid"]
        group_store.add_message(gid, "bot", "ada 的观点", from_sid="s-ada")
        row = group_store.add_message(gid, "bot", "@adams 你怎么看", from_sid="s-ada")
        relays = analyze_relay(gid, "s-ada", row)
        assert relays, "应解析出 adams 为接力目标"
        assert relays[0]["target"] == "s-adams"
        assert relays[0]["relay_depth"] == 1
        assert relays[0]["capped"] is False

    def test_analyze_relay_echo_suppression(self, relay_group):
        from api.routes.group import analyze_relay
        gid = relay_group["gid"]
        group_store.add_message(gid, "bot", "ada 的观点", from_sid="s-ada")
        row = group_store.add_message(gid, "bot", "@ada 再确认", from_sid="s-ada")
        assert analyze_relay(gid, "s-ada", row) == [], "回话 @ 自己不算接力"

    def test_analyze_relay_capped_flag(self, relay_group, monkeypatch):
        from api.routes.group import analyze_relay
        gid = relay_group["gid"]
        monkeypatch.setenv("XIAOLEI_GROUP_RELAY_HOPS", "2")
        # 一条已 depth=2 的回话再 @ 别人 → 下一跳 depth=3 > cap 2 → capped
        row = group_store.add_message(
            gid, "bot", "@adams 再聊", from_sid="s-xg",
            meta={"relay_depth": 2},
        )
        relays = analyze_relay(gid, "s-xg", row)
        assert relays, "深度已超仍应标记 capped 目标"
        assert relays[0]["capped"] is True

    async def test_post_result_triggers_relay_wake(self, relay_group, monkeypatch):
        """POST /results 写回后自动接力（经 delivery._try_relay 起轮）。"""
        gid = relay_group["gid"]
        group_delivery.register()
        group_delivery.set_relay_analyzer(_relay_analyzer_for(relay_group))
        woken = []

        async def fake_wake(sid, task_text, user_id):
            woken.append(sid)
            return {"success": True, "output": "观点"}

        monkeypatch.setattr(group_delivery, "_default_wake", fake_wake)
        monkeypatch.setattr(group_delivery, "_session_info",
                           lambda s: {"sid": s, "state": "idle", "running": False, "has_mailbox": False})

        from api.routes import group as grp
        row = group_store.add_message(gid, "bot", "@adams 接着讨论", from_sid="s-ada")
        grp._maybe_relay_after_result(gid, "s-ada", row)
        await group_delivery.wait_wakes(3.0)
        assert "s-adams" in woken, "results 写回后应接力唤醒 adams"
