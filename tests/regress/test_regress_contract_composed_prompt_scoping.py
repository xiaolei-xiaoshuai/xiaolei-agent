"""回归: 完成契约只能评"本节点自己的任务"，不能把编排脚手架/上游 agent 输出当成本节点要求。

## 现场（2026-10-28 CLI 逐 pattern 真机扫描）

三种 pattern 同一根因翻车 —— `evaluate_completion_contract` 拿到的是**组合后的
prompt**（js_workflow 注入的 `<workflow_context>` + LLM 用模板串内插进来的上游
agent 回答），于是"别人的交付物/别人的结论"被判成"本节点必须产出"：

  · P4 动态批量（run 1793163902）: 全局任务里 `在 /tmp/pat4/ 下创建 a.txt b.txt c.txt`
    被注入到每个 review 节点 → 4 个节点全判 `缺少必需文件: a.txt`
    （a.txt 是 prep 节点用 shell 建的，不是 review 节点的交付物）。
  · P6 迭代循环（run 1793164919）: eval 节点 prompt 里内插了 opt_r1 的回答，
    回答里有"模型声称已验证/测试通过" → 通用兜底把 `验证…测试` 当成"要求跑测试"
    → 判 `尚未运行任务要求的测试: pytest`，而任务根本没提测试。
  · P9 容错并行（run 1793168767）: result 节点 prompt 内插了 search_a_invalid 的
    回答（"…并生成对应的 Markdown 摘要 `search_a_invalid.md`"）→ 把上游产出的
    散文提及当成 result 节点的必需文件 → 判 `缺少必需文件: search_a_invalid.md`。

## 判定原则

契约解析的是**本节点的任务陈述**，不是整段脚手架：
  1. `<workflow_context>…</workflow_context>` 是编排注入的全局任务/阶段/前序结果，
     不是本节点的交付要求 → 解析前摘掉；
  2. 过去时陈述（"已写入/已生成/已经保存"）是**上报事实**，不是指令 → 不算要求；
  3. 通用测试兜底只认祈使动词 `运行/执行/跑/run` 紧邻"测试"，`验证/测试通过` 这类
     描述不算；
  4. 裸文件名在任务里提到的目录下已存在 → 视为"上游已产出"，不算本节点缺口。
"""
from core.multi_agent_v2.agents.completion_contract import (
    evaluate_completion_contract,
    extract_expected_write_paths,
    extract_required_test_commands,
)


# ── 真实 run 回放：P4 动态批量 ───────────────────────────────

_P4_GLOBAL = (
    "创建 3 个测试文本文件到 /tmp/pat4/（a.txt b.txt c.txt），"
    "然后并行审查每个文件，汇总问题最多的文件到 /tmp/pat4/summary.md。"
)
_P4_NODE = (
    '读取并审查 /tmp/pat4/a.txt 的内容，按类别列出问题（内容/格式/逻辑等），'
    '以 JSON 输出 {"file":"a.txt","issues":[...]}，'
    "并将该 JSON 写入 /tmp/pat4/a_review.json"
)


def _composed(global_task: str, node: str, phase: str = "") -> str:
    """复刻 js_workflow._handle_ipc 的注入格式。"""
    parts = ["## 全局任务\n" + global_task]
    if phase:
        parts.append("## 当前阶段\n" + phase)
    return (
        "\n\n<workflow_context>\n" + "\n\n".join(parts)
        + "\n</workflow_context>\n\n" + node
    )


def test_p4_global_task_files_are_not_node_deliverables(tmp_path):
    """P4 真机回放: 全局任务的 a.txt 不得成为 review 节点的必需文件。

    2026-10-28 修: 原版直接拿 /tmp/pat4/a_review.json 做判定 —— 那个文件在真机
    跑过 ④ 之后才存在，测试因此**依赖机器上的残留文件**（删掉 /tmp/pat4 就红）。
    改成 tmp_path 自己造交付物，判定逻辑不变。
    """
    own = tmp_path / "a_review.json"
    own.write_text('{"file": "a.txt", "issues": []}', encoding="utf-8")
    node = _P4_NODE.replace("/tmp/pat4/a_review.json", str(own))
    text = _composed(_P4_GLOBAL, node, phase="审查")
    assert extract_expected_write_paths(text) == [str(own)], (
        "上游/全局任务的 a.txt 被当成了 review 节点交付物（run 1793163902 回归）"
    )
    verdict = evaluate_completion_contract(text, [], can_write=True)
    assert verdict["ok"] is True, f"空工具账本也不该因全局任务文件名判死: {verdict}"


# ── 真实 run 回放：P6 迭代循环 ───────────────────────────────

_P6_GLOBAL = (
    "写一段 Python 冒泡排序函数，迭代优化到代码质量 80 分以上，"
    "每轮记录改进到 /tmp/pat6/iter.md。"
)
_P6_EVAL_ANSWER = (
    "优化完成。\n\n【产物】/Users/Admin/Desktop/bubble_sort.py（3.0 KB）\n"
    "【验证】未运行验证器（只做了写文件/自检，不算验收）\n"
    "【没做】没做验收：改完代码后没有运行验证器；模型声称已验证/测试通过，"
    "但账本里没有验证器运行记录"
)
_P6_EVAL_NODE = (
    "Evaluate the following Python bubble sort code on a scale of 0-100 "
    "for: correctness, readability, performance, type hints, docstrings, "
    "and edge case handling. Return only the integer score.\n"
    "```python\n" + _P6_EVAL_ANSWER + "\n```"
)


def test_p6_embedded_critique_does_not_require_pytest():
    """P6 真机回放: 内插的"声称已验证/测试通过"不得变成 pytest 硬要求。"""
    text = _composed(_P6_GLOBAL, _P6_EVAL_NODE, phase="Iteration Loop")
    assert extract_required_test_commands(text) == [], (
        "把上游回答里的'验证/测试通过'当成'要求跑 pytest'（run 1793164919 回归）"
    )
    verdict = evaluate_completion_contract(text, [], can_write=True)
    assert verdict["missing_tests"] == [], verdict
    assert "测试" not in (verdict["detail"] or ""), verdict


# ── 真实 run 回放：P9 容错并行 ───────────────────────────────

_P9_GLOBAL = (
    "并行搜索三个不存在的网站（a.invalid b.invalid c.invalid）的数据，"
    "个别失败不阻塞，汇总成功结果到 /tmp/pat9/result.md。"
)
_P9_UPSTREAM_ANSWER = (
    "搜索完成，原始数据写入 /tmp/pat9/search_a_invalid.json，"
    "并生成对应的 Markdown 摘要 `search_a_invalid.md`。\n"
    "【产物】/tmp/pat9/search_a_invalid.json；/tmp/pat9/search_a_invalid.md"
)
_P9_RESULT_NODE = (
    "请汇总以下数据源中成功返回的结果（a.invalid, c.invalid），"
    "将合并后的最终报告写入 /tmp/pat9/result.md 文件。\n\n"
    "--- 来源 1 ---\n" + _P9_UPSTREAM_ANSWER
)


def test_p9_upstream_answer_paths_are_not_requirements(tmp_path):
    """P9 真机回放: 上游回答里的路径（已在盘上）不得判成本节点缺口。

    真实 run 的判死文案是 `缺少必需文件: search_a_invalid.md`（裸名）——
    它来自 result 节点 prompt 里内插的 search_a_invalid 回答。
    """
    d = tmp_path / "pat9"
    d.mkdir()
    (d / "search_a_invalid.json").write_text("{}", encoding="utf-8")
    (d / "search_a_invalid.md").write_text("x", encoding="utf-8")
    text = _composed(
        _P9_GLOBAL.replace("/tmp/pat9", str(d)),
        _P9_RESULT_NODE.replace("/tmp/pat9", str(d)),
        phase="汇总输出",
    )
    # 本节点自己要写的 result.md 先落盘（模拟它确实写了）
    (d / "result.md").write_text("done", encoding="utf-8")
    verdict = evaluate_completion_contract(text, [], can_write=True)
    assert verdict["missing_files"] == [], (
        f"上游已产出的文件被当成本节点缺口（run 1793168767 回归）: {verdict}"
    )


def test_bare_filename_satisfied_when_upstream_wrote_it_in_mentioned_dir(tmp_path):
    """裸文件名兜底: 任务提到目录 X/ 且 X 下已有同名文件 → 视为上游已产出，不算缺口。"""
    d = tmp_path / "pat9"
    d.mkdir()
    (d / "search_a_invalid.md").write_text("x", encoding="utf-8")
    (d / "result.md").write_text("done", encoding="utf-8")
    text = (
        f"参照 {d}/ 下的产物；生成 search_a_invalid.md 的摘要，"
        f"并写入 {d}/result.md"
    )
    assert "search_a_invalid.md" in extract_expected_write_paths(text), (
        "前置条件: 裸名应被判成候选交付物（否则本用例测不到兜底）"
    )
    verdict = evaluate_completion_contract(text, [], can_write=True)
    assert "search_a_invalid.md" not in verdict["missing_files"], verdict


# ── 正向对照: 本节点自己的指令仍然必须拦 ─────────────────────

def test_own_directive_still_enforced():
    """本节点自己的"写入 <path>"仍是硬要求（不得因修脚手架而放水）。"""
    text = _composed(_P4_GLOBAL, "把审查结论写入 /tmp/pat4/areview_a_summary.md")
    assert extract_expected_write_paths(text) == ["/tmp/pat4/areview_a_summary.md"]


def test_own_test_command_still_enforced():
    """本节点自己的"运行 pytest"仍是硬要求。"""
    assert extract_required_test_commands("改完代码后运行 pytest tests/ -q") == [
        "pytest tests/ -q"
    ]
    assert extract_required_test_commands("执行测试，确保全绿") == ["pytest"]


def test_past_tense_write_is_not_a_requirement():
    """过去时上报不算指令；祈使句算。"""
    assert extract_expected_write_paths("已写入 /tmp/a/report_old.md") == []
    assert extract_expected_write_paths("已经生成 /tmp/a/report_old.md") == []
    assert extract_expected_write_paths("写入 /tmp/a/report_new.md") == [
        "/tmp/a/report_new.md"
    ]
