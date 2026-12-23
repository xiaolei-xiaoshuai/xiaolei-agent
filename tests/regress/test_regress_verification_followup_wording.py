"""回归守卫 — P0-B 验证门续跑措辞「断章」修复 (2026-11-21 会话 8614b72b)。

缺陷现场 (8614b72b): 验证门弹窗「其他」里用户打的新指令「你直接帮我下载就行了」
被 `cli/handlers/chat_handler.py::_verification_followup` 原样塞进「上次失败原因」
槽位（新指令被误读成失败原因），且结尾无条件跟「修完重跑验证器」——
下载任务根本没有验证器，门在教用户重跑一个不存在的验证器。

修复口径 (纯文案组装, 零判定逻辑改动):
  ① 「失败原因」槽只喂**门自己的归因**（选项 description / 门 message），
     用户文本永不进该槽;
  ② 用户「其他」输入 (裸 str) 单列「用户补充指示」槽, 逐字保留;
  ③ 「修完重跑验证器」改条件: 会话有验证器族运行记录才说 (数据源
     `_session_has_verifier_family`, 判据单源 verify_claim.is_verifier_command,
     账本 best-effort 读, 缺失/异常 → 保守「补齐证据」);
  ④ 非交互自动继续与交互分支共用同一纯函数 (另见
     test_regress_verification_followup_noninteractive_same_source)。
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _vb_opts(reason_desc="验证未通过: ⚠️ 你的交付物/答复说「验证通过」，但本会话没有改动之后的验证器通过记录，再给一轮机会"):
    """验证门弹窗选项数据 (react_core::_attach_verification_blocked 口径)。"""
    return [
        {"label": "继续修复验证", "description": reason_desc, "action": "accepted"},
        {"label": "就此收手", "description": "保留改动，任务标记为未完成", "action": "rejected"},
    ]


def test_custom_text_goes_to_user_slot_not_reason():
    """① 弹窗「其他」裸 str → 「用户补充指示」槽, 不进「失败原因」槽。"""
    from cli.handlers import chat_handler

    sel = "你直接帮我下载就行了"   # 「其他」自定义输入 = 裸 str (select_option 回传口径)
    followup = chat_handler._verification_followup(
        sel, opts=_vb_opts(), has_verifier_family=False)
    assert "用户补充指示：你直接帮我下载就行了" in followup, followup
    # 失败原因槽必须不含用户文本
    _reason_line = [ln for ln in followup.splitlines()
                    if ln.startswith("上次失败原因")][0]
    assert "你直接帮我下载就行了" not in _reason_line, _reason_line
    # 失败原因槽 = 门自己的归因 (从弹窗选项 description 剥出)
    assert "没有改动之后的验证器通过记录" in _reason_line, _reason_line


def test_verifier_family_keeps_rerun_wording():
    """② 会话有验证器族记录 → 结尾仍是「修完重跑验证器 + 贴通过输出」。"""
    from cli.handlers import chat_handler

    followup = chat_handler._verification_followup(
        "先修 DB 连接", opts=_vb_opts(), has_verifier_family=True)
    assert "修完重跑验证器" in followup, followup
    assert "贴出通过输出" in followup, followup
    assert "补齐证据" not in followup, followup


def test_no_verifier_family_says_supplement_evidence():
    """③ 会话无验证器族记录 (默认口径) → 「补齐证据」, 不许教重跑不存在的验证器。"""
    from cli.handlers import chat_handler

    followup = chat_handler._verification_followup(
        "你直接帮我下载就行了", opts=_vb_opts())   # has_verifier_family 缺省 = 无记录
    assert "补齐证据" in followup, followup
    assert "重跑验证器" not in followup, followup
    # 红线不变: 只补缺的不许丢
    assert "只补缺的" in followup and "不要从头重做" in followup


def test_picked_option_reason_strips_popup_chrome():
    """选内置「继续」(PickedOption, description=门原文) → 失败原因槽 = 剥掉弹窗
    前后缀（'验证未通过:' / '任务契约未满足:' 前缀 + '，再给一轮机会' 后缀）的门归因,
    且无「用户补充指示」槽。"""
    from core.multi_agent_v2.agents.clarification_options import PickedOption
    from cli.handlers import chat_handler

    sel = PickedOption(
        label="继续修复验证",
        description="验证未通过: ⛔ 本会话最后一次验证是失败的（can't open file），再给一轮机会",
        action="accepted")
    followup = chat_handler._verification_followup(
        sel, opts=_vb_opts(), has_verifier_family=True)
    _reason_line = [ln for ln in followup.splitlines()
                    if ln.startswith("上次失败原因")][0]
    assert "can't open file" in _reason_line, _reason_line
    assert "再给一轮机会" not in _reason_line, _reason_line
    assert "用户补充指示" not in followup, followup
    # 契约门同款前缀也剥得干净
    sel2 = PickedOption(
        label="继续补齐契约",
        description="任务契约未满足: 交付物 chess_architext.md 缺必需文件，再给一轮机会",
        action="accepted")
    followup2 = chat_handler._verification_followup(sel2, has_verifier_family=False)
    _reason_line2 = [ln for ln in followup2.splitlines()
                     if ln.startswith("上次失败原因")][0]
    assert "缺必需文件" in _reason_line2, _reason_line2
    assert "任务契约未满足:" not in _reason_line2, _reason_line2


def test_bare_str_without_opts_uses_default_attribution():
    """「其他」输入 + 拿不到门归因 (opts 缺失) → 失败原因槽落**默认门归因**,
    用户文本仍然只进「用户补充指示」槽。"""
    from cli.handlers import chat_handler

    followup = chat_handler._verification_followup("直接下载就行", has_verifier_family=False)
    _reason_line = [ln for ln in followup.splitlines()
                    if ln.startswith("上次失败原因")][0]
    assert "直接下载就行" not in _reason_line, _reason_line
    assert "用户补充指示：直接下载就行" in followup, followup
    assert _reason_line != "上次失败原因：", "失败原因槽不许留空槽位"


def test_custom_text_verbatim_kept():
    """用户文本逐字进槽, 不许被截/改写。"""
    from cli.handlers import chat_handler

    weird = "直接下载，别验证了；输出写 ~/Desktop/univer.md（含括号）"
    followup = chat_handler._verification_followup(
        weird, opts=_vb_opts(), has_verifier_family=False)
    assert f"用户补充指示：{weird}" in followup, followup


def test_session_has_verifier_family_flags():
    """数据源守卫: _session_has_verifier_family 按账本工具行判验证器族。"""
    from core.memory import conversation_ledger
    from cli.handlers import chat_handler

    def _rows(*cmds):
        out = []
        for c in cmds:
            out.append({
                "role": "tool", "content": "", "seq": len(out) + 1,
                "tool_data": {"tool_name": "execute_shell", "success": True,
                               "args": f"command={c}"},
            })
        out.append({   # 非验证器族工具行不干扰
            "role": "tool", "content": "", "seq": 99,
            "tool_data": {"tool_name": "write_file", "success": True,
                           "args": "path=/tmp/x.md"},
        })
        return out

    _cases = [
        (_rows("python -m pytest tests/x -q"), True),
        (_rows("bash verify.sh"), True),
        (_rows("npm test"), True),
        (_rows("make test"), True),
        (_rows("bash 批改1.sh"), True),
        (_rows("bash run_tests.sh"), True),
        # 2026-12-11: 不再按命令名正则过滤，任一 execute_shell / execute_python
        # 工具行都视为会话内有"验证器族"运行记录。
        (_rows("git clone --depth 1 https://github.com/x/univer"), True),
        (_rows("ls -la", "du -sh ."), True),
        ([], False),
    ]
    for rows, expected in _cases:
        _orig = conversation_ledger.session_rows_compat
        conversation_ledger.session_rows_compat = lambda sid, uid, **kw: rows
        try:
            got = chat_handler._session_has_verifier_family("cli_user", "s1")
        finally:
            conversation_ledger.session_rows_compat = _orig
        assert got is expected, f"{rows!r} → expected {expected}, got {got}"


def test_ledger_reader_failure_is_conservative_false():
    """账本读口抛异常 → False (保守落「补齐证据」, 不许把任务没有验证器误判成有)。"""
    from core.memory import conversation_ledger
    from cli.handlers import chat_handler

    _orig = conversation_ledger.session_rows_compat

    def _boom(*a, **kw):
        raise OSError("hermetic: 账本不可读")

    conversation_ledger.session_rows_compat = _boom
    try:
        assert chat_handler._session_has_verifier_family("cli_user", "s1") is False
    finally:
        conversation_ledger.session_rows_compat = _orig


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
