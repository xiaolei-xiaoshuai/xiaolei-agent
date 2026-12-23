"""回归: 外层循环「阶段回填块」不许冒充本阶段的任务要求

## 现场（2026-12-13，dd4371a3）

Stage 2 完成后，LoopManager._build_stage_context_block 生成回填块：

    【阶段上下文（系统提示词回填）】
    当前阶段：3 / 3
    已完成阶段：1, 2

    上一阶段（第 2 阶段）产出：
      写入文件：
        - /Users/Admin/Desktop/workflow_demo/verify_run.py
        - /Users/Admin/Desktop/workflow_demo/VERIFICATION_REPORT.md
      上一阶段最终答复（仅供参考，非你的任务）：第 3 阶段完成。

      各任务结果（简览）：
        - [2] 编写并调试 verify_run.py 验收脚本: 成功 真跑验收脚本，采集 12 项检查真实输出…
        - [2] 写验证报告（VERIFICATION_REPORT.md）: 成功 写验证报告，内容含实测证据…

这个回填块被拼接到 Stage 3 的任务描述前面。Stage 3 真实任务是：
    "运行脚本并写验证报告"

但契约提取器 `extract_required_test_commands` 从整段文本（含回填块）里看到了
"真跑验收脚本"、"运行 verify_run.py" 等文本，误判 Stage 3 要求运行测试，
导致虚假拦截：「尚未运行任务要求的测试: .py」

修法：`strip_agent_scaffold()` 新增 `strip_stage_context_block()`，
在提取测试命令/写入路径前剥离阶段回填块。
"""
from core.multi_agent_v2.agents.completion_contract import (
    evaluate_completion_contract,
    extract_expected_write_paths,
    extract_required_test_commands,
    strip_agent_scaffold,
)
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.verify_claim import selftest_issue


# 模拟 Stage 3 收到的完整任务文本（含 Stage 2 回填块）
_STAGE3_TASK_WITH_BACKFILL = """【阶段上下文（系统提示词回填）】
当前阶段：3 / 3
已完成阶段：1, 2

上一阶段（第 2 阶段）产出：
  写入文件：
    - /Users/Admin/Desktop/workflow_demo/verify_run.py
    - /Users/Admin/Desktop/workflow_demo/VERIFICATION_REPORT.md
  上一阶段最终答复（仅供参考，非你的任务）：第 3 阶段完成。

    ## 产出

    `/Users/Admin/Desktop/workflow_demo/`

    | 文件 | 大小 | 内容 |
    |---|---|---|
    | `workflow_engine.py` | 17,998 B | 引擎本体：任务队列 + 状态机 + 事件历史 + 重试/超时/幂等 + Signal |
    | `demo_workflow.py` | 3,664 B | 演示工作流：抓数据 → 生成草稿 → 人工审批 → 发布 → 通知 |
    | `verify_run.py` | 4,611 B | 验收脚本：4 场景 12 项断言 |
    | `VERIFICATION_REPORT.md` | 6,884 B | 验证报告：实测证据 + 能力对照 + 与真 Temporal 差异 + 复现步骤 |
    | `README.md` | 3,466 B | 跑法、语义对照表、差异说明 |

    ## 实跑验收（真实输出）

    ```
    === demo_workflow.py ===
    demo EXIT=0

    === verify_run.py ===
    ======================================================================
    验收结果: 12/12 checks passed
    ===================
    ```
  各任务结果（简览）：
    - [2] 编写并调试 verify_run.py 验收脚本: 成功 真跑验收脚本，采集 12 项检查真实输出
    - [2] 写验证报告（VERIFICATION_REPORT.md）: 成功 写验证报告（VERIFICATION_REPORT.md），内容含实测证据

【本阶段任务】运行脚本并写验证报告

任务要求：
- 运行现有的 demo_workflow.py 和 verify_run.py 验证功能
- 撰写最终验证报告 VERIFICATION_REPORT_FINAL.md
- 确保所有验收通过
"""


def _run(command, output, success=True):
    return {
        "success": success,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": output,
    }


def _wrote(path, content="x = 1\n"):
    return {
        "success": True,
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": content}},
        "result": "written",
    }


# ── 契约提取口径 ─────────────────────────────────────────────

def test_stage_context_block_stripped():
    """阶段回填块应被完整剥离，不残留干扰文本。"""
    stripped = strip_agent_scaffold(_STAGE3_TASK_WITH_BACKFILL)
    # 回填块标记不应残留
    assert "【阶段上下文（系统提示词回填）】" not in stripped
    assert "上一阶段（第 2 阶段）产出" not in stripped
    assert "上一阶段最终答复（仅供参考，非你的任务）" not in stripped
    assert "各任务结果（简览）" not in stripped
    # 回填块内的干扰文本不应残留（但本阶段任务要求里的 verify_run.py 要保留）
    assert "验收脚本" not in stripped
    assert "真跑验收" not in stripped
    # 本阶段真实任务应保留
    assert "【本阶段任务】运行脚本并写验证报告" in stripped
    assert "VERIFICATION_REPORT_FINAL.md" in stripped


def test_upstage_backfill_does_not_become_required_test():
    """上一阶段回填块里的「运行验收脚本」不许变成本阶段的测试要求。"""
    cmds = extract_required_test_commands(_STAGE3_TASK_WITH_BACKFILL)
    # 回填块里提到的 verify_run.py、验收脚本等不应被提取
    assert not any("verify_run" in c for c in cmds), (
        f"回填块里的 verify_run 被误提取为测试要求: {cmds}")
    assert not any("验收脚本" in c for c in cmds), (
        f"回填块里的 验收脚本 被误提取为测试要求: {cmds}")
    # 通用 pytest 兜底也不应被触发（本阶段任务没要求跑测试）
    assert "pytest" not in cmds, f"不该触发 pytest 兜底: {cmds}"


def test_own_requirements_survive():
    """本阶段自己的要求（写 VERIFICATION_REPORT_FINAL.md）必须留下。"""
    paths = extract_expected_write_paths(_STAGE3_TASK_WITH_BACKFILL)
    assert any("VERIFICATION_REPORT_FINAL.md" in p for p in paths), (
        f"本阶段要求的交付物丢失: {paths}")
    # 回填块里的文件不应被提成本阶段交付物
    assert not any("verify_run.py" in p for p in paths), (
        f"回填块文件被误判为本阶段交付物: {paths}")
    assert not any("VERIFICATION_REPORT.md" in p for p in paths), (
        f"回填块文件被误判为本阶段交付物: {paths}")


def _ctx(task, answers=None):
    ctx = RunContext(task_description=task)
    ctx.tool_results = answers or []
    ctx._is_subagent = False
    return ctx


def test_selftest_gate_ignores_upstage_backfill():
    """本阶段任务没要求自测，上一阶段回填里的「验收/自测」不该逼它跑自测。"""
    task = (
        "请运行现有脚本并撰写最终报告 VERIFICATION_REPORT_FINAL.md。\n\n"
        "【阶段上下文（系统提示词回填）】\n"
        "当前阶段：3 / 3\n"
        "上一阶段（第 2 阶段）产出：\n"
        "  各任务结果（简览）：\n"
        "    - [2] 编写并调试 verify_run.py 验收脚本: 成功 真跑验收脚本，采集 12 项检查真实输出\n"
        "    - [2] 写验证报告: 成功 运行 python3 verify_run.py 全部 12 项通过，已通过系统验证\n"
        "\n【本阶段任务】运行脚本并写验证报告"
    )
    ctx = _ctx(task, [_wrote("~/Desktop/VERIFICATION_REPORT_FINAL.md")])
    # 本阶段没要求自测（没写 __main__，没说"运行 python xxx.py 自测"）
    # 回填块里的「运行 python3 verify_run.py 全部通过」不该触发自测门
    assert selftest_issue(ctx) is None, "不该被回填块里的验收文本触发自测门"


def test_selftest_gate_still_fires_for_own_requirement():
    """正面对照：本阶段自己要求自测且没跑 → 仍要拦。"""
    task = (
        "请创建 ~/Desktop/stage3/verify_final.py，含 __main__ 自测，运行 python3 verify_final.py 验证。\n\n"
        "【阶段上下文（系统提示词回填）】\n"
        "当前阶段：3 / 3\n"
        "上一阶段产出：...\n"
        "\n【本阶段任务】创建验证脚本"
    )
    ctx = _ctx(task, [
        _wrote("~/Desktop/stage3/verify_final.py",
               'def main():\n    pass\n\n\nif __name__ == "__main__":\n    main()\n'),
    ])
    issue = selftest_issue(ctx)
    assert issue is not None
    assert issue["kind"] == "selftest_not_run"


def test_contract_passes_when_stage_writes_its_own_deliverable():
    """本阶段写了自己的交付物且没要求测试 → 契约通过。"""
    results = [
        _wrote("~/Desktop/VERIFICATION_REPORT_FINAL.md", "# Final Report\nAll good."),
    ]
    ev = evaluate_completion_contract(_STAGE3_TASK_WITH_BACKFILL, results)
    assert ev["missing_tests"] == [], ev["detail"]
    assert ev["failed_tests"] == [], ev["detail"]
    assert ev["ok"] is True, ev["detail"]


def test_contract_still_flags_missing_own_deliverable():
    """正面对照：本阶段没写自己的交付物时，契约照旧拦住。"""
    task = (
        "请撰写最终报告 ~/Desktop/stage3/final_report.md。\n\n"
        "【阶段上下文（系统提示词回填）】\n"
        "当前阶段：3 / 3\n"
        "上一阶段产出：...\n"
        "\n【本阶段任务】写最终报告"
    )
    results = [_run("ls -la ~/Desktop/stage3", "other.txt")]
    ev = evaluate_completion_contract(task, results)
    assert ev["ok"] is False
    assert any("final_report.md" in p for p in ev["missing_files"]), ev
