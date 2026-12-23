"""回归: 质检验证器证据取「最后一次判定得出来」的运行, 不被尾部 None 诊断遮住 (发现⑫)。

根因 (goal/loop 极限实测 S2 b9f2977c): 会话尾部是一条判定为 None 的 benchmark
heredoc (无 pass/fail 信号), 旧实现取 runs[-1] (最后一次被识别为验证器的运行) →
它把**前面真绿**的 pytest 事实 ("11 passed") 整个遮住 → 质检 prompt 渲染成
「判定: NONE / 证据行:（无）」→ temp-0 质检员确定性 3 连 FAIL, 把真跑绿的交付物
判成「无事实支撑的测试通过声明」→ quality_check_failed → 外层循环 waiting_for_user。

修法 (react_core._verification_evidence_for_prompt): 改取 verify_claim.latest_verification
(最后一次**判定得出来**的 pass/fail 运行, 跳过 None/unknown), 只在**完全没有**判定
得出的运行时才回退 runs[-1] (此时如实渲染「判定: None」, 不误放行)。

真机对照: 同一份绿色交付物, 若 pytest -q 是最后一条验证器运行 (重驱 bf57e297)
→ QC 通过 all_done; 若尾部是 None 诊断 (原始 b9f2977c) → QC 3 连 FAIL。本守卫锁
「尾部 None 不得遮住前面真绿的判定」, 且全 None 时不误放行。

hermetic: SimpleNamespace ctx 鸭子 + 纯 dict tool_results, 无真 LLM / 无外网。
"""
from types import SimpleNamespace

from core.multi_agent_v2.agents import react_core as rc
from core.multi_agent_v2.agents import verify_claim as vc


def _shell(command, data):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": True,
        "result": {"ok": True, "data": data},
    }


def _ctx(tools):
    return SimpleNamespace(task_description="t", tool_results=list(tools))


def test_surfaces_last_decisive_pass_over_none_tail():
    """尾部 None 诊断运行不得遮住前面真绿的 pytest 事实。"""
    runs = [
        _shell("bash verify.sh", "11/11 checks passed\n"),
        # 尾部 benchmark: 验证器命令但无 pass/fail/exit 信号 → verdict None
        _shell("python3 -m pytest test_bench.py", "collected 0 items in 0.01s"),
    ]
    # 前置确认: 第二条确实判定不出来 (verdict None), 否则测试失去意义
    assert vc.latest_verification(runs) is not None
    tail = vc.verification_runs(runs)[-1]
    assert tail["verdict"] is None, "尾部必须是 None 判定: %s" % tail
    ev = rc._verification_evidence_for_prompt(_ctx(runs))
    assert "判定: pass" in ev, "必须取到前面真绿的 pass, 不得被尾部 None 遮成 NONE: %s" % ev
    assert "判定: None" not in ev, ev


def test_surfaces_last_decisive_fail_over_none_tail():
    """尾部 None 不得遮住前面真红的 fail (误放行红线不变)。"""
    runs = [
        _shell("bash verify.sh", "2/11 checks passed\n"),
        _shell("python3 -m pytest test_bench.py", "collected 0 items in 0.01s"),
    ]
    ev = rc._verification_evidence_for_prompt(_ctx(runs))
    assert "判定: fail" in ev, "前一次 fail 必须如实透出, 不得被尾部 None 遮绿: %s" % ev
    assert "判定: None" not in ev, ev


def test_all_none_falls_back_to_raw_tail_honestly():
    """全都没判定得出 (无 pass/fail) → 回退 runs[-1] 如实渲染「判定: None」, 不误放行。"""
    runs = [
        _shell("python3 -m pytest test_a.py", "collected 0 items in 0.01s"),
        _shell("python3 -m pytest test_b.py", "collected 0 items in 0.02s"),
    ]
    assert vc.latest_verification(runs) is None, "本例应无判定得出的运行"
    ev = rc._verification_evidence_for_prompt(_ctx(runs))
    assert "判定: None" in ev, "全 None 须如实渲染 None (不误放行): %s" % ev


def test_no_verifier_runs_empty():
    """完全没有 shell/python 工具运行 → verification_runs 返回 []，evidence 为空串。"""
    runs = [
        _tool_result("write_file", None, {"ok": True, "path": "/tmp/x.md"}),
    ]
    assert vc.verification_runs(runs) == []
    assert rc._verification_evidence_for_prompt(_ctx(runs)) == ""


def _shell(command, data):
    return _tool_result("execute_shell", command, {"ok": True, "data": data})


def _shell_result(command, data, result=None):
    """构造一条 tool_result 行（兼容原 _shell 签名与 write_file 行）。"""
    if result is None:
        result = {"ok": True, "data": data}
    return _tool_result("execute_shell", command, result)


def _tool_result(tool_name, command, result):
    return {
        "tool_call": {"name": tool_name, "arguments": {"command": command}},
        "success": True,
        "result": result,
    }


def test_guard_imports_latest_verification_not_raw_tail():
    """源码结构锚: _verification_evidence_for_prompt 必须经 latest_verification 取判定
    (回归锚, 防改回 runs[-1] 裸取)。"""
    src = open(
        "core/multi_agent_v2/agents/react_core.py", encoding="utf-8"
    ).read()
    # 函数体里必须 import 且使用 latest_verification
    assert "latest_verification" in src, "必须用 latest_verification 取判定得出的运行"


if __name__ == "__main__":
    import sys
    sys.exit(__import__("pytest").main([__file__, "-v"]))
