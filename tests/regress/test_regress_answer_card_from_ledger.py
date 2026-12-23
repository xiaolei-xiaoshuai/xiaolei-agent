"""回归守卫: 答复里的产物/验证只能来自账本, 不能听模型自述 (2026-10-26)

配套 answer_card.build_facts():
  - 产物 = 本会话成功 write_file/edit_file 的真实路径（含大小）；
  - 验证 = verify_claim 认的验证器运行事实；没跑就写"未运行验证器"；
  - 模型自己在正文里说"已写入/验证通过"不能点亮任何事实。
"""
import types

from core.multi_agent_v2.agents.answer_card import AnswerShape, build_facts, render_card


def _run(cmd: str, text: str, ok: bool = True):
    return {
        "success": ok,
        "tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
        "result": text,
    }


def _write(path: str):
    return {
        "success": True,
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "result": "written",
    }


def _ctx(tool_results, files=None, **kw):
    base = dict(
        task_description="<当前任务>\n修 pipeline 并跑测试\n</当前任务>",
        _goal_anchor="",
        _written_files=files or [],
        tool_results=tool_results,
        plan=[],
        task_progress=None,
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_artifact_paths_from_ledger(tmp_path):
    f = tmp_path / "out.md"
    f.write_text("hello", encoding="utf-8")
    ctx = _ctx([_write(str(f))])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert [a["path"] for a in facts.artifacts] == [str(f)]
    assert facts.artifacts[0]["bytes"] == 5


def test_code_artifact_without_verifier_is_not_verified(tmp_path):
    f = tmp_path / "pipeline.py"
    f.write_text("print('x')", encoding="utf-8")
    ctx = _ctx([_write(str(f))])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert facts.verification.startswith("未运行验证器")
    assert facts.verification_ok is False
    # 没做验收要进 open_items（"没做"栏不能空着骗人）
    assert any("验收" in x for x in facts.open_items)


def test_doc_artifact_does_not_nag_for_verifier(tmp_path):
    f = tmp_path / "summary.md"
    f.write_text("hello", encoding="utf-8")
    ctx = _ctx([_write(str(f))])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert "文档/数据" in facts.verification
    assert facts.verification_ok is True
    assert not any("验收" in x for x in facts.open_items)


def test_verifier_pass_is_reported(tmp_path):
    f = tmp_path / "out.md"
    f.write_text("hello", encoding="utf-8")
    ctx = _ctx([
        _write(str(f)),
        _run("pytest -q", "5 passed in 0.12s"),
    ])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert facts.verification.startswith("通过：")
    assert "5 passed" in facts.verification
    assert facts.verification_ok is True
    assert facts.status == "completed"


def test_verifier_fail_is_reported_and_blocks_completed(tmp_path):
    f = tmp_path / "out.md"
    f.write_text("hello", encoding="utf-8")
    ctx = _ctx([
        _write(str(f)),
        _run("pytest -q", "1 failed, 4 passed", ok=True),
    ])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert facts.verification.startswith("失败：")
    assert any("验证未通过" in x for x in facts.open_items)
    assert facts.status == "partial"


def test_failed_exit_reason_becomes_human_open_item(tmp_path):
    ctx = _ctx([], files=[])
    facts = build_facts(ctx, exit_reason="missing_deliverable")
    assert any("交付物" in x for x in facts.open_items)
    assert facts.status == "partial"


def test_card_never_invents_verification(tmp_path):
    f = tmp_path / "out.md"
    f.write_text("hello", encoding="utf-8")
    ctx = _ctx([_write(str(f))])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    raw = "已完成：文件已写入并验证通过。"
    out = render_card(facts, raw, AnswerShape.USER_FACING)
    # 正文仍是模型原话（我们不改写），但事实页脚必须如实说\"未运行验证器\"
    assert "验证通过" in out
    assert "【验证】未运行验证器" in out


def test_model_verification_claim_without_ledger_is_flagged(tmp_path):
    from core.multi_agent_v2.agents.answer_card import finalize_answer
    f = tmp_path / "pipeline.py"
    f.write_text("print('x')", encoding="utf-8")
    ctx = _ctx([_write(str(f))])
    ctx.final_answer = "已修复 pipeline，测试全部通过。"
    card = finalize_answer(ctx, exit_reason="completed_with_answer")
    assert card is not None
    assert any("声称已验证" in x for x in card.facts.open_items)
    assert card.facts.status == "partial"


def test_code_artifact_with_py_selftest_is_verified(tmp_path):
    """python3 <带 __main__ 守卫的 .py> 真跑通过也算验证器证据。

    06_puzzle-solver 现场（2026-12-11）：`python3 validate.py` 全部通过，但
    _VERIFIER_CMD_RE 不认 `python3 <script>.py`，导致 answer_card 的
    _verification_facts 判 ver_ok=False、status=partial，批改 FAIL。
    修复后应回落到 _selftest_evidence_ok，判 ver_ok=True、status=completed。
    """
    script = tmp_path / "validate.py"
    script.write_text(
        "if __name__ == '__main__':\n"
        "    print('ALL VALIDATIONS PASSED')\n",
        encoding="utf-8",
    )
    ctx = _ctx([
        _write(str(script)),
        _run(
            f"python3 {script}",
            "ALL VALIDATIONS PASSED\nEXIT=0",
        ),
    ])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert facts.verification_ok is True, facts.verification
    assert facts.status == "completed", facts.status


def test_py_selftest_without_main_guard_is_not_verified(tmp_path):
    """python3 普通 .py（无 __main__ 守卫）跑成功 ≠ 验证器证据。"""
    script = tmp_path / "pipeline.py"
    script.write_text("print('done')\n", encoding="utf-8")
    ctx = _ctx([
        _write(str(script)),
        _run(f"python3 {script}", "done"),
    ])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert facts.verification_ok is False, facts.verification
    assert facts.status == "partial", facts.status


def test_verifier_pass_before_last_write_is_stale(tmp_path):
    """先跑测试通过、后又改文件 → 卡上不能写\"通过\"（与验证器证据门同口径）。"""
    f = tmp_path / "pipeline.py"
    f.write_text("print('x')", encoding="utf-8")
    ctx = _ctx([
        _run("pytest -q", "5 passed in 0.1s"),   # idx 0: 先跑
        _write(str(f)),                           # idx 1: 后改
    ])
    facts = build_facts(ctx, exit_reason="completed_with_answer")
    assert facts.verification.startswith("最后一次验证早于最后一次写文件")
    assert facts.verification_ok is False
    assert any("重跑验证" in x for x in facts.open_items)
