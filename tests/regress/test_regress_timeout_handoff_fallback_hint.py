"""回归守卫: 硬超时/失败的 <subagent_handoff> 必须带降级指引 (fallback_hint)。

来源: 2026-10-28 cli.py 真实跑 (XIAOLEI_SUBAGENT_TIMEOUT=45) 实测 — 主代理拿到
partial(rounds=0) 后**不会自动降级**, 而是再派子代理连烧 3 次 (~170s 白烧)。
根因: 硬超时的 handoff 里没有降级指引; "急需结果请自行批量读"这句只挂在
llm_unavailable_suspended 分支的 error 文案里 (spawn.py first_call_timeout 分支),
硬超时 (state="error") 的 handoff 完全没有。

修法: `_render_handoff_card` 在 state="error" 时追加 <fallback_hint> 节点,
指引主代理自行批量读 did_read 中的文件, 而不是重新派子代理再烧一次超时。
scope: 只对 state="error" 出 hint; completed / idle_timeout / 空 handoff 不出 (零回归)。
"""
import sys, os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from core.multi_agent_v2.agents.subagent.spawn import _render_handoff_card


def _handoff(state: str, did_read=None):
    return {
        "state": state,
        "session_id": "testsid",
        "error": "子代理执行超时 (45s)" if state == "error" else "",
        "did_read": did_read or [],
        "did_write": [],
    }


def test_error_state_handoff_carries_fallback_hint():
    """state="error" 的手交卡必须含 <fallback_hint>, 且指明"自行读, 别重派"。"""
    card = _render_handoff_card(_handoff("error", did_read=["/tmp/a.py"]), state="error")
    assert "<fallback_hint>" in card, "error 手交卡缺 <fallback_hint> 节点"
    assert "自行" in card, "hint 必须告诉主代理可以自己动手"
    assert "重新派" in card or "重派" in card, "hint 必须劝阻重新派子代理"


def test_hard_timeout_error_text_also_gets_hint():
    """硬超时 (error='子代理执行超时 (Ns)') 的形态同样出 hint — Run 2 的实测场景。"""
    h = _handoff("error", did_read=["/tmp/proj/src/x.py"])
    h["error"] = "子代理执行超时 (45s)"
    card = _render_handoff_card(h, state="error")
    assert "<fallback_hint>" in card
    assert "/tmp/proj/src/x.py" in card  # did_read 照常保留, hint 不能挤掉断点


def test_completed_handoff_has_no_hint():
    """成功路径零回归: state="completed" 不出 hint。"""
    card = _render_handoff_card(_handoff("completed"), state="completed")
    assert "<fallback_hint>" not in card


def test_idle_timeout_handoff_has_no_hint():
    """idle_timeout 有自己的语义 (可续接), 本守卫的 scope 只锁 error, 不外溢。"""
    card = _render_handoff_card(_handoff("idle_timeout"), state="idle_timeout")
    assert "<fallback_hint>" not in card


def test_empty_handoff_still_empty():
    """handoff=None → '' (零回归, 原有契约)。"""
    assert _render_handoff_card(None, state="error") == ""
