"""回归守卫 — P0-B 验证门非交互自动继续与交互分支共用同一措辞源 (2026-11-21)。

方案 §7: 「非交互自动继续走同一措辞源」—— `_non_interactive_auto_continue` 选出的
「继续」PickedOption 与交互分支用户选/输入的结果, 都进同一个纯函数
`_verification_followup` 组装措辞; 且 4 处调用点 (两 handler × 交互/非交互) 都要把
**门归因数据源** (`opts=_vb_opts`) 与**验证器族数据源**
(`has_verifier_family=_session_has_verifier_family(uid, sess)`) 传进措辞函数,
不许任何一处退回旧的「无条件重跑验证器 + 失败原因槽吃用户文本」写法。
"""
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SRC = (PROJECT_ROOT / "cli" / "handlers" / "chat_handler.py").read_text(encoding="utf-8")


def _vb_opts():
    return [
        {"label": "继续修复验证",
         "description": "验证未通过: ⚠️ 没有改动之后的验证器通过记录，再给一轮机会",
         "action": "accepted"},
        {"label": "就此收手", "description": "保留改动，任务标记为未完成",
         "action": "rejected"},
    ]


def test_auto_continue_feeds_same_pure_function(monkeypatch):
    """非交互自动「继续」→ 同函数出措辞: 门归因进失败原因槽, 无「用户补充指示」槽,
    无验证器族记录时结尾是「补齐证据」。"""
    from cli.handlers import chat_handler
    monkeypatch.setattr(chat_handler, "_is_interactive_tty", lambda: False)
    monkeypatch.setattr(chat_handler, "_session_has_verifier_family",
                        lambda uid, sid: False)

    meta = {"verification_blocked": True, "verification_blocked_retries": 0,
            "clarification_options": _vb_opts()}
    auto, sel = chat_handler._non_interactive_auto_continue(meta, _vb_opts())
    assert auto is True and sel is not None
    followup = chat_handler._verification_followup(
        sel, opts=meta["clarification_options"],
        has_verifier_family=chat_handler._session_has_verifier_family("u", "s"))
    _reason_line = [ln for ln in followup.splitlines()
                    if ln.startswith("上次失败原因")][0]
    assert "没有改动之后的验证器通过记录" in _reason_line, _reason_line
    assert "再给一轮机会" not in _reason_line, _reason_line
    assert "用户补充指示" not in followup, followup
    assert "补齐证据" in followup and "重跑验证器" not in followup, followup


def test_interactive_bare_str_and_auto_share_wording():
    """交互「其他」裸 str 与非交互 PickedOption 走同一函数, 槽位口径一致:
    失败原因槽永远 = 门归因; 用户文本只可能出现在「用户补充指示」槽。"""
    from core.multi_agent_v2.agents.clarification_options import PickedOption
    from cli.handlers import chat_handler

    opts = _vb_opts()
    auto_sel = PickedOption(
        label=opts[0]["label"], description=opts[0]["description"],
        action="accepted")
    interactive = "你直接帮我下载就行了"   # 交互「其他」裸 str
    f_auto = chat_handler._verification_followup(
        auto_sel, opts=opts, has_verifier_family=False)
    f_user = chat_handler._verification_followup(
        interactive, opts=opts, has_verifier_family=False)
    for f in (f_auto, f_user):
        _reason = [ln for ln in f.splitlines()
                   if ln.startswith("上次失败原因")][0]
        assert "你直接帮我下载就行了" not in _reason, f
        assert "没有改动之后的验证器通过记录" in _reason, f
    assert "用户补充指示：你直接帮我下载就行了" in f_user
    assert "用户补充指示" not in f_auto


def test_all_four_call_sites_pass_data_sources(monkeypatch):
    """源码钉: 4 处调用点 (两 handler × 自动/交互) 全部传 opts= 与
    has_verifier_family=_session_has_verifier_family(...) — 少传任一 = 措辞回退
    到「断章」旧行为。"""
    _n_flag = len(re.findall(
        r"has_verifier_family\s*=\s*_session_has_verifier_family\(", SRC))
    assert _n_flag >= 4, f"调用点必须传验证器族数据源 (实测 {_n_flag} 处)"
    _n_opts = len(re.findall(r"_verification_followup\(\s*_vb_sel,\s*opts=_vb_opts",
                             SRC))
    assert _n_opts >= 4, f"调用点必须传门归因数据源 opts= (实测 {_n_opts} 处)"
    # 旧断章写法不许回来: 失败原因槽吃 sel 自身 (getattr(sel, 'description', ... or sel))
    assert not re.search(
        r"getattr\(sel,\s*['\"]description['\"],\s*[^)]*\bor\b\s*sel\b", SRC,
        re.S), "失败原因槽不许再回落吃 sel 自身 (裸 str = 用户文本)"


def test_call_site_resolves_flag_from_session_ledger():
    """源码钉: 调用点的数据源是「会话账本」(user_id + session_id), 不是任务文本猜。"""
    _m = re.search(
        r"has_verifier_family\s*=\s*_session_has_verifier_family\(\s*"
        r"([^,]+?)\s*,\s*([^)]+?)\s*\)", SRC)
    assert _m, "调用点必须按 (user_id, session_id) 解析验证器族数据源"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
