"""回归守卫：完成契约的测试判定读事实回执（任务要求的测试跑红不能放行）。

现场（2026-11-09 真实场景 demo）：任务要求「跑一遍 pytest 再交」，agent 跑了
`pytest` 但测试失败。旧 `_test_output_ok` 只看工具层 success + 文本里抠
"N failed"——而 pytest 的失败输出经 execute_shell 本地模式时工具层往往仍
success=True，且失败摘要未必含 "failed" 字样 → 跑红被当成跑绿，完成门放行。

修：`completion_contract._test_output_ok` 先读 `fact_receipt.did_pass()`
（结构化退出码）—— did_pass=False（有回执且退出码非 0 / 工具层失败）直接判红；
无回执（老快照/老调用方）退回纯文本口径，行为不变。

与 tests/regress/test_regress_deliverable_run_must_succeed.py 同批，只锁
「契约门」这一个消费点（verify_claim 层已有守卫，不重复）。
"""
from core.multi_agent_v2.agents import completion_contract as cc

TASK = "改完代码跑一遍 pytest 再交"


def _res(name, success, text, fact=None, args=None):
    out = {"tool_call": {"name": name, "arguments": args or {}},
           "success": success, "result": {"content": [{"text": text}]}}
    if fact is not None:
        out["result"]["_fact"] = fact
    return out


def _fact(exit_code, ok=True):
    return {"kind": "exec", "tool": "execute_shell", "ok": ok,
            "exit": exit_code, "mode": "local"}


def test_pytest_failed_receipt_blocks_contract():
    """任务要求 pytest；实际跑了 pytest 但回执 exit=1（跑红）→ 判失败测试。"""
    results = [_res("execute_shell", True,
                    "tests/test_a.py::test_x FAILED",
                    fact=_fact(1), args={"command": "pytest tests/"})]
    v = cc.evaluate_completion_contract(TASK, results, can_write=True)
    assert v["ok"] is False
    assert v["failed_tests"], f"跑红必须进 failed_tests: {v['detail']}"


def test_pytest_passed_receipt_passes_contract():
    """任务要求 pytest；实际跑了 pytest 且回执 exit=0（跑绿）→ 放行。"""
    results = [_res("execute_shell", True, "3 passed",
                    fact=_fact(0), args={"command": "pytest tests/"})]
    v = cc.evaluate_completion_contract(TASK, results, can_write=True)
    assert v["ok"] is True, v["detail"]
    assert not v["failed_tests"] and not v["missing_tests"]


def test_no_receipt_keeps_text_caliber():
    """无回执（老快照）→ 退回纯文本口径，新旧行为一致：

    - 工具层 success=False → 判红（旧行为保留）
    - 文本含 "N failed" 字样 → 判红（旧行为保留）
    - 文本无失败字样且 success=True → 放行（旧行为保留）
    """
    fail_by_success = _res("execute_shell", False, "whatever",
                           args={"command": "pytest tests/"})
    v1 = cc.evaluate_completion_contract(TASK, [fail_by_success], can_write=True)
    assert v1["ok"] is False and v1["failed_tests"]

    fail_by_text = _res("execute_shell", True, "1 failed, 2 passed",
                        args={"command": "pytest tests/"})
    v2 = cc.evaluate_completion_contract(TASK, [fail_by_text], can_write=True)
    assert v2["ok"] is False and v2["failed_tests"]

    pass_text = _res("execute_shell", True, "3 passed",
                     args={"command": "pytest tests/"})
    v3 = cc.evaluate_completion_contract(TASK, [pass_text], can_write=True)
    assert v3["ok"] is True, v3["detail"]
