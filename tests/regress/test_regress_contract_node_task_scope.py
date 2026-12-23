"""回归: 完成契约"必需文件"只看节点自己的任务，组合体里夹带的路径不算。

## 现场（2026-10-29 十种 pattern 真机验收，⑦ 五跑 / ⑩ 五跑 / ⑧ 四跑反复出现）

  ⑦  run 1793202451: `login_design` 实际只设计（写进文件的是别的节点），却报
      `缺少必需文件: /tmp/pat7/login_plan.md`，整条 694s 作废
  ⑩  run 1793201696: `engine_module` 真写了 `/tmp/pat10/src/engine.js`，
      却报 `缺少必需文件: /tmp/pat10/src/engine.js`（bricks/renderer 都 done）
  ⑧  run 1793198940: 分析节点 `缺少必需文件: /tmp/pat8/analysis.md` 同形态

## 根因（用五跑脚本反查确认）

LLM 生成的 workflow 脚本几乎都用**模板变量**拼 prompt：

    const loginPlanPath = "/tmp/pat7/login_plan.md"
    ... `...将完整方案写入文件：${loginPlanPath} ...`

js_workflow 把整段"全局任务 + 上游 agent 回答"注入每个节点 prompt
（`<workflow_context>`）。于是**下游节点的组合任务文本**里同时出现：
  - 设计节点的 `login_plan.md`（作为"上游回答/上下文"被塞进来）
  - 审查节点的 `login_security_review.md`（自己真正要写的）
  - 模板变量实参展开后的路径字面量

`extract_expected_write_paths` 把它们**全部**提成"本节点必需文件" →
节点只写了自己负责的那一个（或职责是审查、根本不写文件）→
完成契约判 `completion_contract_unmet` → 节点失败 → $dag 下游全 skip。

这是 2026-10-28 "完成契约只看本节点任务"（`68f2804`）的同根因**再次复发**：
那次修的是 `<workflow_context>` 注入的全局任务文本，这次是注入的上游 agent
回答里夹带的路径。`_goal_anchor`（节点自己的原始任务）没有单独传给契约评估，
`task_description` 拿到的是组合体。

## 修法

`evaluate_completion_contract(task_text, tool_results, *, can_write, node_task="")`：
- 若传入 `node_task`（节点自己的原始任务，`_classification_task(ctx)`），
  "必需文件/测试命令/提示目录"都**只从它提取**；
- 组合体（task_text）只作背景，不作要求来源。

`react_core` 两处调用点（`_completion_contract_gate` + 收尾咽喉）改传
`_classification_task(ctx)`。

## 守卫

  - 组合任务含 2 路径、本节点任务只含 1 路径 → 只 1 条必需
  - 上游回答夹带路径 → 不提取
  - 模板变量原文（${loginPlanPath}）→ 不提取
  - 不传 node_task → 旧行为不变（组合任务即任务）
  - 空 node_task（主代理无 _goal_anchor 场景）→ 回落组合任务
"""
from core.multi_agent_v2.agents.completion_contract import evaluate_completion_contract


def _written_tool_result(path: str):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": str(path)}},
        "result": {"output": f"written {path}"},
        "success": True,
    }


def _mk(tmp_path, name: str) -> str:
    f = tmp_path / name
    f.write_text("# 内容\n", encoding="utf-8")
    return str(f)


def test_combined_task_does_not_leak_upstream_paths(tmp_path):
    """组合任务（含上游回答里塞进来的别节点路径）不该污染本节点要求。"""
    plan = _mk(tmp_path, "login_plan.md")
    review = _mk(tmp_path, "login_security_review.md")
    combined = (
        "<workflow_context>\n"
        f"任务: 设计登录方案写 {plan}，再审查写 {review}\n"
        f"上游回答: 方案已写入 {plan}，包含密码哈希、会话…\n"
        "</workflow_context>\n"
        f"【本节点任务】审查方案漏洞，写 {review}"
    )
    node_task = f"审查方案漏洞，写 {review}"
    v = evaluate_completion_contract(
        combined, [_written_tool_result(review)], node_task=node_task
    )
    assert v["ok"], f"本节点写了自己负责的文件却被判缺: {v['detail']}"


def test_node_task_scopes_required_files(tmp_path):
    """本节点只要求 1 个文件，组合体里的第 2 个不算。"""
    design = str(tmp_path / "a_design.md")   # 上游要写、但本节点不负责 → 不存在
    review = _mk(tmp_path, "a_review.md")
    combined = f"上游: 写 {design}。本节点: 写 {review}"
    node_task = f"写 {review}"
    v = evaluate_completion_contract(
        combined, [_written_tool_result(review)], node_task=node_task
    )
    assert v["ok"], f"上游路径被误当本节点要求: {v['detail']}"
    # 对照：不传 node_task（旧行为）→ 组合体里上游的 design 路径也被提成本节点要求
    old = evaluate_completion_contract(combined, [_written_tool_result(review)])
    assert old.get("missing_files") == [design], (
        "对照失败: 组合体应把上游路径也算必需（证明 node_task 有区分度）"
    )


def test_template_var_paths_not_extracted(tmp_path):
    """脚本里未展开的模板变量 `${loginPlanPath}` 不应被当成路径。"""
    plan = _mk(tmp_path, "plan.md")
    task = f"设计并写入 ${{loginPlanPath}}（见变量定义），再写 {plan}"
    v = evaluate_completion_contract(
        task, [_written_tool_result(plan)], node_task=task
    )
    assert v["ok"], f"模板变量误提: {v['detail']}"


def test_no_node_task_keeps_legacy_behavior(tmp_path):
    """不传 node_task → 组合任务即任务（向后兼容）。"""
    report = _mk(tmp_path, "report.md")
    notes = str(tmp_path / "notes.md")
    # "写 A 和 B" 的"和"字会抑制 B 的写意图（_near_optional_hint / 连词消歧），
    # 只提取 report —— 这正是旧行为的真实面目；这里锁定它不回归。
    v1 = evaluate_completion_contract(
        f"写 {report}", [_written_tool_result(report)]
    )
    assert v1["ok"]
    # 不写则判缺：任务点名一个本轮没创建的路径（绝对路径 → 严格存在性判定）
    absent = str(tmp_path / "absent.md")
    v_missing = evaluate_completion_contract(f"写 {absent}", [])
    assert v_missing.get("missing_files") == [absent]


def test_empty_node_task_falls_back_to_combined(tmp_path):
    """node_task 空串 → 回落用组合任务（主代理/无 _goal_anchor 场景）。"""
    missing = str(tmp_path / "z_report.md")   # 不创建，真缺
    v = evaluate_completion_contract(f"写 {missing}", [], node_task="   ")
    assert v.get("missing_files") == [missing]


def test_react_core_callsite_passes_node_task():
    """react_core 两处调用点必须传 node_task（源码级）。"""
    from pathlib import Path
    src = (
        Path(__file__).resolve().parents[2]
        / "core" / "multi_agent_v2" / "agents" / "react_core.py"
    ).read_text(encoding="utf-8")
    assert src.count("node_task=_classification_task(ctx)") >= 2, (
        "react_core 的契约调用点没传 node_task → 组合体路径会再次污染本节点要求"
    )
