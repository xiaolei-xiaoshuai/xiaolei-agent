"""守卫: _normalize 保留 core 挂的 action 字段 (rejected/accepted)。

根因 (2026-11-21 用户现场「收手仍执行」):
react_core 挂载的 clarification_options 里「收手」项带 `"action": "rejected"`，
但 cli/popups._normalize 只保留 label/description/preview，把 action 丢掉了。
后续 _make_picked(o) 的默认 action="accepted" 让 PickedOption.action 恒为 "accepted"，
chat_handler 的判据 `action in ("accepted","edited")` 对「收手」也判 True → 继续执行。

守卫点:
  1. _normalize 必须保留 dict 项的 action 键（存在才写，缺失不写 — 向后兼容）。
  2. _make_picked(o, action=o.get("action","accepted")) 在选中"收手"选项时如实产出 rejected。
  3. 老调用（无 action 键的 norm）行为不变（默认 accepted，零差异）。
"""
import pytest

from cli.popups import _normalize, _make_picked


def test_normalize_preserves_action():
    norm = _normalize([
        {"label": "继续修复", "description": "d", "action": "accepted"},
        {"label": "就此收手", "description": "d", "action": "rejected"},
    ])
    assert norm[0].get("action") == "accepted", "accepted 字段丢失"
    assert norm[1].get("action") == "rejected", "rejected 字段丢失"


def test_normalize_omits_action_when_absent():
    # 老调用（core 未挂 action）→ norm 里不应凭空多出 action 键
    norm = _normalize([{"label": "X", "description": ""}])
    assert "action" not in norm[0], "无 action 键的老选项不应被注入默认值"


def test_make_picked_respects_rejected_action():
    o = {"label": "收手", "description": "d", "action": "rejected"}
    # _make_picked 默认 action="" (不显式传) → 读 o["action"] → rejected
    po = _make_picked(o)
    assert po.action == "rejected"
    assert po.is_rejected


def test_make_picked_defaults_accepted_when_no_action_in_norm():
    o = {"label": "Y", "description": ""}
    po = _make_picked(o)
    assert po.action == "accepted"


def test_normalize_preserves_label_and_description_unchanged():
    norm = _normalize([
        {"label": "L", "description": "D", "preview": {"kind": "text", "text": "T"},
         "action": "rejected"},
    ])
    assert norm[0]["label"] == "L"
    assert norm[0]["description"] == "D"
    assert norm[0]["preview"] == {"kind": "text", "text": "T"}
    assert norm[0]["action"] == "rejected"


def test_str_option_gets_no_action():
    norm = _normalize(["plain_str_option"])
    assert norm[0]["label"] == "plain_str_option"
    assert "action" not in norm[0]
