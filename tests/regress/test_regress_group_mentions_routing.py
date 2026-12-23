"""回归守卫: BOT 大圈 P0 基础层 —— @ 定向解析 + 群路由策略 + 群消息流落账。

来源: 2026-10-31 用户拍板的「圈外再套大圈」方案（OpenMausBot Group 模式移植）。
行为面:
  1. @ 边界规则: URL 里的 /@ada 不算; 名字后跟词字符不前缀误中
  2. 路由优先级: 显式 @ > @all 扇出 > 无 @ 派 lead > lead 缺失 = none
  3. 群消息落账: user 消息带 routed_to/mode; bot 结果只许群成员写
  4. auto_router（P1 槽位）: 超时/异常/返回 None 一律静默回退 lead（快速、可失败、有退路）
"""
import os
from pathlib import Path

import pytest

# hermetic: 群持久化走 state_dir（XIAOLEI_STATE_DIR 覆盖即时生效）
os.environ.setdefault("XIAOLEI_STATE_DIR", str(Path(__file__).parent / "_state_group_test"))

from core.group import dispatch as group_dispatch
from core.group import store as group_store
from core.group.mentions import (
    is_mention_boundary,
    is_mention_name_continuation,
    mentioned_targets,
)
from core.group.routing import Group, route

MEMBERS = [
    {"id": "s-ada", "name": "ada"},
    {"id": "s-adams", "name": "adams"},
    {"id": "s-xg", "name": "xiaogou"},
]


def _group(lead="s-ada"):
    return Group(
        gid="g1",
        name="回归群",
        member_sids=["s-ada", "s-adams", "s-xg"],
        lead_sid=lead,
        members=MEMBERS,
    )


class TestMentionBoundary:
    def test_url_at_sign_is_not_mention(self):
        text = "看 https://x.com/@ada 这个"
        assert mentioned_targets(text, MEMBERS) == []

    def test_opening_paren_is_boundary(self):
        assert mentioned_targets("(@ada) 跑一下", MEMBERS) == ["s-ada"]

    def test_markdown_bold_at(self):
        assert mentioned_targets("**@ada** 干活", MEMBERS) == ["s-ada"]

    def test_longer_name_no_prefix_hit(self):
        # @ada 不得命中 adams
        assert mentioned_targets("@ada 跑", MEMBERS) == ["s-ada"]
        assert mentioned_targets("@adams 跑", MEMBERS) == ["s-adams"]

    def test_name_continuation_rejects(self):
        assert is_mention_name_continuation("m") is True
        assert is_mention_name_continuation("4") is True
        assert is_mention_name_continuation(" 跑一下") is False
        assert is_mention_name_continuation("") is False

    def test_boundary_after_cjk_no_false_hit(self):
        # 全角括号放行, 中文字符前缀不算边界
        assert is_mention_boundary("（@ada", 1) is True
        assert is_mention_boundary("见@ada", 1) is False

    def test_cjk_member_name(self):
        ms = [{"id": "s-z", "name": "小黑"}]
        assert mentioned_targets("@小黑 查一下", ms) == ["s-z"]

    def test_all_tokens(self):
        for tok in ("all", "所有人"):
            text = f"@{tok} 各自报告"
            hits = mentioned_targets(text, MEMBERS, all_token_sentinel="ALL")
            assert "ALL" in hits, tok


class TestRoutingPolicy:
    def test_explicit_mention_wins(self):
        d = route(_group(), "@xiaogou 跑一遍回归")
        assert d.targets == ["s-xg"] and d.mode == "mention"

    def test_multiple_mentions_kept_in_order(self):
        d = route(_group(), "@ada @xiaogou 协作一下")
        assert d.targets == ["s-ada", "s-xg"] and d.mode == "mention"

    def test_all_fans_out_everyone(self):
        d = route(_group(), "@all 各自报告")
        assert d.targets == ["s-ada", "s-adams", "s-xg"] and d.mode == "all"

    def test_no_mention_goes_to_lead(self):
        d = route(_group(), "跑一遍回归")
        assert d.targets == ["s-ada"] and d.mode == "lead"

    def test_lead_missing_falls_back_to_first_member(self):
        g = _group()
        g.lead_sid = None
        d = route(g, "干活")
        assert d.targets == ["s-ada"] and d.mode == "lead"

    def test_empty_group_is_none(self):
        g = Group(gid="g0", name="空", member_sids=[], lead_sid=None, members=[])
        d = route(g, "干活")
        assert d.empty and d.mode == "none"

    def test_removed_member_mention_ignored(self):
        g = _group()
        g.member_sids = ["s-ada"]  # xiaogou 已移出群
        d = route(g, "@xiaogou 跑")
        assert d.mode == "mention" and d.targets == []

    def test_auto_router_used_only_when_no_explicit_mention(self):
        seen = []

        def auto(group, text, members):
            seen.append(text)
            return {"sid": "s-xg"}

        d = route(_group(), "@ada 跑", auto_router=auto)
        assert d.mode == "mention" and seen == []  # 显式 @ 不走 auto

        d2 = route(_group(), "跑", auto_router=auto)
        assert d2.targets == ["s-xg"] and d2.mode == "auto"

    def test_auto_router_failure_falls_back_to_lead(self):
        def boom(*a, **k):
            raise TimeoutError("router 超时")

        d = route(_group(), "跑", auto_router=boom)
        assert d.targets == ["s-ada"] and d.mode == "lead"

        d2 = route(_group(), "跑", auto_router=lambda *a: None)
        assert d2.targets == ["s-ada"] and d2.mode == "lead"

        d3 = route(_group(), "跑", auto_router=lambda *a: {"sid": "not-a-member"})
        assert d3.targets == ["s-ada"] and d3.mode == "lead"


class TestGroupStore:
    def setup_method(self):
        import tempfile

        self.tmp = Path(tempfile.mkdtemp())
        os.environ["XIAOLEI_STATE_DIR"] = str(self.tmp)

    def test_create_get_delete(self):
        row = group_store.create_group("测试群", ["s1", "s2"], lead_sid="s2")
        assert row["lead_sid"] == "s2"
        assert group_store.get_group(row["gid"])["name"] == "测试群"
        assert group_store.delete_group(row["gid"]) is True
        assert group_store.get_group(row["gid"]) is None

    def test_lead_default_first_member(self):
        row = group_store.create_group("群", ["s1", "s2"])
        assert row["lead_sid"] == "s1"

    def test_bad_lead_rejected(self):
        row = group_store.create_group("群", ["s1"], lead_sid="s9")
        assert row["lead_sid"] == "s1"  # 不在成员里的 lead 回退首位

    def test_create_requires_name_and_members(self):
        with pytest.raises(ValueError):
            group_store.create_group("", ["s1"])
        with pytest.raises(ValueError):
            group_store.create_group("群", [])

    def test_member_names_persisted_in_row(self):
        # 2026-10-31 T2 现场：member_names 曾只在 create 响应上贴、不落库 →
        # detail/list 端点回带不了，前端说话人标签/@ 补全只能显示 sid。
        row = group_store.create_group("群", ["s1", "s2"], member_names={"s1": "小雷", "s2": "助手"})
        assert row["member_names"] == {"s1": "小雷", "s2": "助手"}
        assert group_store.get_group(row["gid"])["member_names"] == {"s1": "小雷", "s2": "助手"}
        # 非成员 sid / 空名被滤掉
        row2 = group_store.create_group("群2", ["s1"], member_names={"s1": "小雷", "sX": "外人", "s2": ""})
        assert group_store.get_group(row2["gid"])["member_names"] == {"s1": "小雷"}
        # 未给 member_names → 键缺席（前端 sid 兜底），不是空 dict
        row3 = group_store.create_group("群3", ["s1"])
        assert "member_names" not in group_store.get_group(row3["gid"])

    def test_messages_append_and_read(self):
        row = group_store.create_group("群", ["s1"])
        m1 = group_store.add_message(row["gid"], "user", "跑", routed_to=["s1"], mode="lead")
        m2 = group_store.add_message(row["gid"], "bot", "跑完了", from_sid="s1")
        rows = group_store.read_messages(row["gid"])
        assert [r["role"] for r in rows] == ["user", "bot"]
        assert m1["seq"] == 0 and m2["seq"] == 1
        assert m2["from_sid"] == "s1"

    def test_post_to_missing_group_raises(self):
        with pytest.raises(KeyError):
            group_store.add_message("nope", "user", "x")


class TestDispatchHookSlot:
    def test_default_noop_safe(self):
        group_dispatch.set_dispatch_hook(None)
        d = route(_group(), "@ada 跑")
        # 不抛 = 通过（默认 no-op + 日志）
        group_dispatch.dispatch("g1", d, {"text": "@ada 跑"})
        assert group_dispatch.get_dispatch_hook() is None

    def test_hook_invoked_with_decision(self):
        calls = []
        group_dispatch.set_dispatch_hook(lambda gid, dec, msg: calls.append((gid, dec.targets)))
        try:
            d = route(_group(), "@xiaogou 跑")
            group_dispatch.dispatch("g1", d, {"text": "x"})
            assert calls == [("g1", ["s-xg"])]
        finally:
            group_dispatch.set_dispatch_hook(None)
