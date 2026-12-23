"""回归守卫: /btw P2 — 子代理 mailbox 旁路 (2026-11-17).

P2 红线:
  1. enqueue_btw: 非 mailbox session 拒绝 (同 interrupt_agent 红线, 不静默吞)。
  2. drain_btw: 只取 kind="btw", 其余消息保留 (区别于 drain 全清)。
  3. spawn 收尾: btw 消息附 <btw_asides> 只读块, 不翻 success / 不置 interrupted。
  4. harness.txt 有 btw_asides 行 (提示词认知: 只读参考不改变目标)。
"""
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_MAILBOX = _REPO / "core" / "multi_agent_v2" / "agents" / "subagent" / "mailbox.py"
_SPAWN = _REPO / "core" / "multi_agent_v2" / "agents" / "subagent" / "spawn.py"
_HANDLER = _REPO / "cli" / "handlers" / "btw_handler.py"
_HARNESS = _REPO / "prompts" / "system" / "harness.txt"


class TestEnqueueBtw:
    def test_helper_exists(self):
        src = _MAILBOX.read_text(encoding="utf-8")
        assert "def enqueue_btw" in src, "mailbox 应有 enqueue_btw helper"
        assert "kind=\"btw\"" in src, "btw 消息 kind 应为 'btw'"
        assert "DeliveryMode.QUEUE_ONLY" in src, "btw 走 QUEUE_ONLY 不唤醒"

    def test_rejects_non_mailbox_session(self):
        """非 mailbox session 返回 False (同 interrupt_agent 红线)。"""
        from core.multi_agent_v2.agents.subagent import mailbox as mb
        ok = mb.enqueue_btw("nonexistent-sid-000", "问题")
        assert ok is False, "非 mailbox session 应拒绝 (不静默吞)"


class TestDrainBtw:
    def test_only_btw_kind_removed(self):
        src = _MAILBOX.read_text(encoding="utf-8")
        assert "def drain_btw" in src, "Mailbox 应有 drain_btw (只取 btw, 保留其余)"
        assert 'if m.kind == "btw"' in src, "drain_btw 应按 kind 过滤"

    def test_spawn_uses_drain_btw(self):
        src = _SPAWN.read_text(encoding="utf-8")
        assert "_mailbox.drain_btw()" in src, "spawn 收尾应调 drain_btw 提取插话备注"

    def test_drain_btw_preserves_other_kinds(self):
        """行为: drain_btw 只取 btw, interrupt/completed 等保留在队列。"""
        from core.multi_agent_v2.agents.subagent.mailbox import (
            Mailbox, InterAgentMessage, DeliveryMode)
        mb = Mailbox()
        mb.enqueue(InterAgentMessage("root", "[interrupt] stop", kind="interrupt"),
                   mode=DeliveryMode.QUEUE_ONLY)
        mb.enqueue(InterAgentMessage("root", "[btw] 改了什么", kind="btw"),
                   mode=DeliveryMode.QUEUE_ONLY)
        got = mb.drain_btw()
        assert len(got) == 1 and got[0].kind == "btw", "drain_btw 应只取 btw"
        # interrupt 仍在队列 (没被 drain_btw 吃掉)
        assert any(m.kind == "interrupt" for m in mb._queue), "非 btw 消息应保留"
        # 二次 drain_btw → 空 (btw 已取走)
        assert mb.drain_btw() == [], "btw 取走后二次 drain 应为空"


class TestBtwAsidesNoSuccessFlip:
    def test_appends_btw_asides_block(self):
        src = _SPAWN.read_text(encoding="utf-8")
        assert "<btw_asides>" in src, "btw 消息应附 <btw_asides> 只读块"
        assert "不改变目标" in src, "btw_asides 应标注'只读/不改变目标'"

    def test_handler_wiring(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert "_btw_to_subagent" in src, "handler 应有 P2 子代理目标选择"
        assert "enqueue_btw" in src, "handler 应调 mailbox.enqueue_btw"


class TestHarnessCognition:
    def test_btw_asides_row(self):
        src = _HARNESS.read_text(encoding="utf-8")
        assert "btw_asides" in src, "harness.txt 应有 btw_asides 认知行"
        assert "只读" in src or "不改变目标" in src, "应标注只读参考语义"


class TestAtRouting:
    """P2 @子代理短名 路由: 解析 + 入 mailbox + 不可达提示。"""

    def test_split_at_target(self):
        from cli.handlers.btw_handler import _split_at_target
        # @token 在词首/空格后 → 拆出目标 + 剩余问题
        rest, tgt = _split_at_target("刚才 @task_1 卡在哪了")
        assert tgt == "task_1" and "卡在哪" in rest
        rest2, tgt2 = _split_at_target("@abc 进度如何")
        assert tgt2 == "abc" and "进度如何" in rest2
        # 无 @ → 目标空, 剩余=原文
        rest3, tgt3 = _split_at_target("没有目标")
        assert tgt3 == "" and rest3 == "没有目标"

    def test_resolve_subagent_matches_sid_prefix(self):
        from cli.handlers.btw_handler import _resolve_subagent
        # 无在跑子代理 (测试环境) → 返回空, 不崩
        assert _resolve_subagent("nobody") in ("", None)

    def test_handle_btw_routes_at_target(self):
        """handle_btw 带 @ 目标且解析到 sid → 调 _btw_to_subagent (不弹面板)。"""
        import cli.handlers.btw_handler as bh
        called = {}
        def fake_route(cli, sid, q):
            called["sid"] = sid
            called["q"] = q
            return True
        orig = bh._btw_to_subagent
        bh._btw_to_subagent = fake_route
        try:
            class FakeCli:
                session_id = "s1"; user_id = "u1"
            class Cmd:
                action = "进度如何 @sub_7"; remaining = ""
            # monkeypatch _resolve_subagent 让 @sub_7 → sid
            bh._resolve_subagent = lambda t: "real-sid" if t == "sub_7" else ""
            bh.handle_btw(FakeCli(), Cmd())
            assert called.get("sid") == "real-sid", "应路由到解析出的 sid"
        finally:
            bh._btw_to_subagent = orig

    def test_unreachable_target_emits_hint(self):
        """@ 目标解析不到 (无在跑子代理) → 回落到 P0/P1 主任务路径 (不报错)。"""
        import cli.handlers.btw_handler as bh
        orig = bh._resolve_subagent
        bh._resolve_subagent = lambda t: ""  # 解析不到
        try:
            class FakeCli:
                session_id = "s1"; user_id = "u1"
            class Cmd:
                action = "随便 @nobody"; remaining = ""
            # 非 TUI + 无 LLM → 走 _non_tui_btw (input 被 EOF 兜底), 不崩
            bh.handle_btw(FakeCli(), Cmd())
        finally:
            bh._resolve_subagent = orig
