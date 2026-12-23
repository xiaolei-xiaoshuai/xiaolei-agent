"""回归守卫: 验证证据绝不渲染成整条 tool_results 条目的 dict repr (2026-12-14)

现场: 《我的市长父亲》2万字作文 run（session 67843b16 / goal ec8df142），
卡片【验证】脚注渲染成
    通过：cd ".../我的市长父亲" && cat 00_前言与目录.md > "《我的市… → {'tool_call':
        {'name': 'execute_shell', 'arguments': {'command': '...05_第九十章与
——两个叠加缺陷：
  ① verify_claim._tool_text 取不到可读文本时 fall-through 成 `str(整个条目)`，
     把 tool_call/arguments 的 dict repr 泄进「证据行」，再被 _evidence_line 200 字
     切一半（用户看到的"截断"）；
  ② 该 dict repr 里内嵌的命令文字让「退出码 0」正则误判成 verdict=pass
     （证据门被自己的 repr 骗过）。
  ③ answer_card 的【验证】行又把命令 _short_cmd 60 字截断，用户拍板"截断了我还看啥"。

修法（本守卫钉死）：
  - _tool_text 只返回工具输出本身的可读文本；取不到的形状一律 ""，
    绝不 str(整个条目)。content 可以是纯字符串（个别 executor 路径），要原样取。
  - shapeless 条目（result=None / {}）不得靠 dict repr 判 pass。
  - answer_card【验证】行不再 60 字截断命令，且 evidence 强制 str。
"""
import types

from core.multi_agent_v2.agents.verify_claim import verification_runs, _tool_text
from core.multi_agent_v2.agents.answer_card import build_facts

_CMD = (
    'cd "/Users/Admin/Desktop/我的市长父亲" && cat 00_前言与目录.md '
    '> "《我的市长父亲》全文.md" && for f in 01_第一二章.md 02_第三四章.md '
    '03_第五六章.md 04_第七八章.md 05_第九十章与尾声.md; do e "$f"; done'
)
_CLEAN_TEXT = "◆ execute_shell\n[沙盒] ✅ 执行成功(退出码 0)\n合并后汉字数: 20206"


def _entry(result, ok=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": _CMD}},
        "success": ok,
        "result": result,
    }


def _std_shell_entry():
    """标准 content-list 形状的 shell 条目（验证器真跑通过）。"""
    return _entry({"content": [{"text": _CLEAN_TEXT}]})


def _shapeless_shell_entry():
    """shapeless（result={}）的 shell 条目 —— 现场《我的市长父亲》最后一条的形状。"""
    return _entry({})


def _write(path):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "success": True,
        "result": "written",
    }


def _run_single(result, ok=True):
    runs = verification_runs([_entry(result, ok)])
    return runs[0] if runs else {}


def _leaks_repr(evidence: str) -> bool:
    return "tool_call" in evidence or evidence.startswith("{'") or "arguments" in evidence


def test_shapeless_entry_does_not_leak_repr_or_pass():
    """result=None / {} → 证据行不得是 dict repr，也不得靠 repr 判 pass。"""
    for result in (None, {}):
        r = _run_single(result)
        ev = r.get("evidence", "")
        assert not _leaks_repr(ev), f"shapeless result={result!r} 泄 dict repr: {ev!r}"
        assert r.get("verdict") != "pass", (
            f"shapeless result={result!r} 不得凭 dict repr 内嵌文字判 pass"
        )


def test_content_as_bare_string_is_extracted_not_dropped():
    """content 直接是纯字符串（个别 executor 路径）→ 原样取，不当 shapeless 丢。"""
    r = _run_single({"content": _CLEAN_TEXT})
    ev = r.get("evidence", "")
    assert not _leaks_repr(ev)
    assert "退出码 0" in ev, f"应取到 content 纯字符串里的证据行: {ev!r}"
    assert r.get("verdict") == "pass"


def test_standard_content_list_still_clean():
    """标准 content list 形状照旧判 pass、证据是干净一行（不是 dict repr）。"""
    r = _run_single({"content": [{"text": _CLEAN_TEXT}]})
    ev = r.get("evidence", "")
    assert not _leaks_repr(ev)
    assert r.get("verdict") == "pass"
    assert "执行成功" in ev or "退出码" in ev


def test_tool_text_never_returns_entry_repr():
    """_tool_text 任何取不到可读文本的形状都返回 ''，绝不 str(整个条目)。"""
    for entry in (_entry(None), _entry({}), _entry({"foo": "bar"})):
        out = _tool_text(entry)
        assert out == "", f"未识别形状应返回 '' 而非条目 repr: {out!r}"


def test_old_shape_top_level_data_is_extracted():
    """旧格式条目顶层直接挂 data/output（无 result 键）→ 取顶层文本。"""
    entry = {
        "tool_call": {"name": "execute_shell", "arguments": {"command": _CMD}},
        "success": True,
        "data": _CLEAN_TEXT,
    }
    assert _tool_text(entry) == _CLEAN_TEXT
    r = verification_runs([entry])[0]
    assert not _leaks_repr(r.get("evidence", ""))


def _ctx(tool_results, files=None):
    return types.SimpleNamespace(
        task_description="<当前任务>\n写一部 2 万字作文\n</当前任务>",
        _goal_anchor="",
        _written_files=files or [],
        tool_results=tool_results,
        plan=[],
        task_progress=None,
    )


def test_card_verification_line_not_truncated_at_60(tmp_path):
    """卡片【验证】行命令不再 60 字截断：能看到命令尾部，且证据不是 dict repr。"""
    f = tmp_path / "pipeline.py"
    f.write_text("print('x')", encoding="utf-8")
    ctx = _ctx([_write(str(f)), _std_shell_entry()], files=[str(f)])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    line = facts.verification
    # 命令尾部（60 字之后）必须出现 → 没被 _short_cmd 截断
    assert "05_第九十章与尾声" in line, f"命令尾部被截断: {line!r}"
    # 证据是干净一行，不是 dict repr
    assert not _leaks_repr(line), f"卡片脚注泄 dict repr: {line!r}"
    assert "退出码 0" in line or "执行成功" in line
    assert facts.verification_ok is True
    assert facts.status == "completed"


def test_card_verification_line_shapeless_is_clean_no_pass(tmp_path):
    """shapeless 条目下卡片脚注不得出现 dict repr，也不得虚报通过。"""
    f = tmp_path / "pipeline.py"
    f.write_text("print('x')", encoding="utf-8")
    ctx = _ctx([_write(str(f)), _shapeless_shell_entry()], files=[str(f)])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert not _leaks_repr(facts.verification), facts.verification
    # 命令照旧完整展示（不截断、不 dict 化）
    assert "05_第九十章与尾声" in facts.verification, facts.verification
    # 不得虚报"通过："（证据取不到 → 结果不确定 / 未运行，不假成功）
    assert not facts.verification.startswith("通过："), facts.verification
    assert facts.verification_ok is False
