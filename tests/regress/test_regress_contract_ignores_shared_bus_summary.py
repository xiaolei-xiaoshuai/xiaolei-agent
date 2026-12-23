"""回归: 「📋 其他 Agent 已有成果」注入块不许冒充本节点的任务要求

## 现场（2026-11-03，/orchestrate 2 实跑 run 1793680085，sortpy_code 节点）

节点真实收到的任务正文（`~/.xiaolei/sessions/2026-11-03_122633_.../session.md`）：

    <workflow_context>
    ## 当前阶段
    排序脚本生成
    </workflow_context>

    请在 ~/Desktop/postfix_orch3/sortpy_code.py 路径下创建一个 Python 文件…
    - 包含 if __name__ == "__main__" 自测代码，运行后输出排序结果
    …

    📋 其他 Agent 已有成果:
      └─ 任务完成。已创建 `…/notes_md_notes.md`，内容包含项目背景、使用说明
         （运行 `postfix_orch3_sort.py`）、扩展方向三个章节…交付物已通过系统验证。

节点写了 `sortpy_code.py` 并真跑了它（三种排序结果一致），最后判定却是
**「尚未运行任务要求的测试: postfix_orch3_sort.py」** → 节点 failed、DAG false。

根因：`work_agent.execute` 的 SharedBus 工作记忆把**上一个节点（notes）的成果摘要**
追加进 `task.description`。摘要里那句「使用说明（运行 `postfix_orch3_sort.py`）…
已通过系统验证」被契约当成**本节点的测试要求**——「运行」动词 + `.py` + 60 字内的
「验证」语义全命中，于是要求跑一个本节点根本不该产出的文件。

修法：`completion_contract.strip_agent_scaffold()` 统一剥脚手架（回放块 / 续接元数据 /
`<workflow_context>` / SharedBus 成果块），契约与自测门都走它。
`_SHARED_BUS_BLOCK_RE` 从「📋 其他 Agent 已有成果:」切到文末（该块永远追加在末尾）。
"""
from core.multi_agent_v2.agents.completion_contract import (
    evaluate_completion_contract,
    extract_expected_write_paths,
    extract_required_test_commands,
    strip_agent_scaffold,
)
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.verify_claim import selftest_issue

# 现场原文（run 1793680085 sortpy_code 节点的 task.description，逐字照抄）
_LIVE_TASK = """<workflow_context>
## 当前阶段
排序脚本生成
</workflow_context>

请在 ~/Desktop/postfix_orch3/sortpy_code.py 路径下创建一个 Python 文件，实现排序算法，总行数不少于 80 行。
要求：
- 文件名必须为 sortpy_code.py
- 文件路径必须为 ~/Desktop/postfix_orch3/sortpy_code.py
- 包含至少一种经典排序算法（如快速排序）
- 包含 if __name__ == "__main__" 自测代码，运行后输出排序结果
- 代码需有注释，总行数不少于 80 行
- 确保 Python 语法正确

📋 其他 Agent 已有成果:
  └─ 任务完成。

已创建 `/Users/Admin/Desktop/postfix_orch3/notes_md_notes.md`，内容包含项目背景、使用说明（运行 `postfix_orch3_sort.py`）、扩展方向三个章节，符合标准 Markdown 格式要求，文件行数满足不少于 50 行的标准，交付物已通过系统验证。"""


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

def test_upstream_summary_does_not_become_required_test():
    cmds = extract_required_test_commands(_LIVE_TASK)
    assert not any("postfix_orch3_sort.py" in c for c in cmds), (
        f"上游节点的成果摘要被当成本节点的测试要求: {cmds}")


def test_node_own_requirements_survive():
    """剥脚手架只剥注入块，本节点自己的要求必须留下。"""
    stripped = strip_agent_scaffold(_LIVE_TASK)
    assert "sortpy_code.py" in stripped
    assert "if __name__ == \"__main__\"" in stripped
    assert "其他 Agent 已有成果" not in stripped
    assert "notes_md_notes.md" not in stripped
    # 上游节点提到的文件名不许被提成本节点的交付物
    assert not any("notes_md_notes" in p for p in extract_expected_write_paths(_LIVE_TASK))
    assert not any("postfix_orch3_sort.py" in p for p in extract_expected_write_paths(_LIVE_TASK))


def test_workflow_context_still_stripped():
    stripped = strip_agent_scaffold(_LIVE_TASK)
    assert "<workflow_context>" not in stripped
    assert "当前阶段" not in stripped


def test_contract_passes_when_node_ran_its_own_script():
    results = [
        _wrote("~/Desktop/postfix_orch3/sortpy_code.py"),
        _run(
            "cd ~/Desktop/postfix_orch3 && python3 sortpy_code.py",
            "原始数据： [38, 27, 43]\n三种排序结果一致： True",
        ),
    ]
    ev = evaluate_completion_contract(_LIVE_TASK, results)
    assert ev["missing_tests"] == [], ev["detail"]
    assert ev["failed_tests"] == [], ev["detail"]
    assert ev["ok"] is True, ev["detail"]


def test_contract_still_flags_missing_deliverable():
    """正面对照：本节点没写自己的交付物时，契约照旧拦住。"""
    task = (
        "写入 ~/Desktop/probe5/own.py（实现 md5 封装，含 __main__ 自测）。\n\n"
        "📋 其他 Agent 已有成果:\n"
        "  └─ 上一个节点写了 notes.md 并已通过系统验证。"
    )
    results = [_run("ls -la ~/Desktop/probe5", "notes.md")]
    ev = evaluate_completion_contract(task, results)
    assert ev["ok"] is False
    assert any("own.py" in p for p in ev["missing_files"]), ev


# ── 自测门同样不许被上游摘要带偏 ─────────────────────────────

def _ctx(task, answers=None):
    ctx = RunContext(task_description=task)
    ctx.tool_results = answers or []
    ctx._is_subagent = False
    return ctx


def test_selftest_gate_ignores_upstream_summary():
    """本节点任务没要求自测，上游摘要里出现「自测/验证」不该逼它跑自测。"""
    task = (
        "请创建 ~/Desktop/probe5/hash.py（实现 md5 封装）。\n\n"
        "📋 其他 Agent 已有成果:\n"
        "  └─ 上一个节点完成了排序自测，运行 python3 old_sort.py 全部通过，已通过系统验证。"
    )
    ctx = _ctx(task, [_wrote("~/Desktop/probe5/hash.py")])
    assert selftest_issue(ctx) is None


def test_selftest_gate_still_fires_for_own_requirement():
    """正面对照：本节点自己要求自测且没跑 → 仍要拦。"""
    task = (
        "请创建 ~/Desktop/probe5/hash2.py，含 __main__ 自测，运行 python3 hash2.py 验证。\n\n"
        "📋 其他 Agent 已有成果:\n"
        "  └─ 上一个节点写了 notes.md。"
    )
    ctx = _ctx(task, [
        _wrote("~/Desktop/probe5/hash2.py",
               'def main():\n    pass\n\n\nif __name__ == "__main__":\n    main()\n'),
    ])
    issue = selftest_issue(ctx)
    assert issue is not None
    assert issue["kind"] == "selftest_not_run"
