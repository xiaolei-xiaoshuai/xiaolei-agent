"""回归: 完成门进循环 — 交付物必须引用实抓数据, 否则判"未完成"而非 ✅。

根因 (2026-09-21 GitHub 任务事故): 报告型任务写交付物时不引用实抓条目
(自造/泛化), 旧 P0-prodgate 只做事后诊断 (零交付+问句收尾)。修复 = 把
"交付物引用了实抓数据 (具体 repo 名出现在结果里)" 校验从诊断升级成
_postcondition_gate 每个释放点的前置门: 拦下时清 final_answer、注入纠正指令,
继续循环; 循环结束时 exit_reason=data_reference_missing, 留下未完成快照可 -c 续接。

修复位置:
  - core/multi_agent_v2/agents/react_core.py: _extract_fetched_item_names /
    _data_reference_gate + _postcondition_gate 释放点接线 (plan_complete /
    plan_deliverable_ok / deliverable_verified / production_complete) +
    循环后兜底 final_answer 救援被 _data_ref_blocked 标记阻断
守卫目标 (SimpleNamespace ctx 鸭子类型, 纯函数断言, hermetic):
  1) 投影结果里能提取出条目名 (剥 key= 前缀)
  2) 产出型任务 + 实抓 N 条 + 交付物零引用 → blocked, exit_reason=data_reference_missing
  3) 交付物引用了任一条目 (full_name 或 repo 短名 / write_file 内容) → 放行
  4) 非产出型任务 / 无数据抓取 / 子代理 → no-op 不误伤
  5) _postcondition_gate 释放点: 拦截 → (True, "data_reference_missing"); 引用 → plan_complete
"""
import json
from types import SimpleNamespace

from core.multi_agent_v2.agents import react_core as rc


def _proj_text(names):
    lines = [f"[JSON 投影] 字段 'items' 共 {len(names)} 条，展示前 {len(names)} 条"]
    for i, n in enumerate(names, 1):
        lines.append(f"{i}. full_name={n} | stargazers_count={i * 10}")
    return "\n".join(lines)


def _ctx(task, final_answer="", tools=(), **over):
    ns = SimpleNamespace(task_description=task, tool_results=list(tools),
                         final_answer=final_answer, exit_reason="",
                         _is_subagent=False, forced_instructions="")
    for k, v in over.items():
        setattr(ns, k, v)
    return ns


def _fetch(names):
    return {"tool_call": {"name": "fetch_url",
                          "arguments": {"url": "https://api.github.com/search/repositories?q=x"}},
            "success": True,
            "result": {"ok": True, "data": _proj_text(names)}}


def test_extract_names_from_projection():
    names = rc._extract_fetched_item_names(_ctx("生成报告", tools=[_fetch(["owner0/repo0", "owner1/repo1"])]))
    assert names == ["owner0/repo0", "owner1/repo1"], f"key= 前缀必须剥掉: {names}"


def test_extract_names_from_raw_json_legacy():
    payload = json.dumps({"items": [{"full_name": f"o{i}/r{i}"} for i in range(4)]})
    tools = [{"tool_call": {"name": "fetch_url", "arguments": {}}, "success": True,
              "result": {"ok": True, "data": payload}}]
    assert rc._extract_fetched_item_names(_ctx("t", tools=tools)) == ["o0/r0", "o1/r1", "o2/r2", "o3/r3"]


def test_blocked_when_deliverable_cites_nothing():
    ctx = _ctx("调研 GitHub 最佳爬虫框架, 生成报告",
               final_answer="报告已写好, 总体结论是 X。",
               tools=[_fetch([f"owner{i}/repo{i}" for i in range(6)])])
    blocked, instr = rc._data_reference_gate(ctx)
    assert blocked
    assert ctx._data_ref_blocked is True
    assert ctx.exit_reason == "data_reference_missing", "拦截后必须判'未完成'"
    assert ctx.final_answer == "", "拦截必须清掉 ✅ 答案"
    assert "owner0/repo0" in instr, "纠正指令要告诉模型缺什么"
    assert "只补抓" in instr, "纠正指令必须带'只补抓缺的, 别从头重做'约束"


def test_passes_when_final_answer_cites_repo():
    ctx = _ctx("调研 GitHub 最佳爬虫框架, 生成报告",
               final_answer="推荐 owner3/repo3, 链接 https://github.com/owner3/repo3。",
               tools=[_fetch([f"owner{i}/repo{i}" for i in range(4)])])
    blocked, _ = rc._data_reference_gate(ctx)
    assert not blocked
    assert ctx._data_ref_blocked is False


def test_passes_when_repo_short_name_cited():
    ctx = _ctx("生成 GitHub 报告",
               final_answer="第一名是 repo3。",
               tools=[_fetch(["owner3/repo3"])])
    assert not rc._data_reference_gate(ctx)[0]


def test_passes_when_written_file_cites_data():
    write = {"tool_call": {"name": "write_file",
                           "arguments": {"path": "/tmp/report.html",
                                          "content": "TOP 项目: owner5/repo5, star 数万"}},
             "success": True, "result": {"ok": True, "data": "w"}}
    ctx = _ctx("生成 GitHub 报告", final_answer="报告已生成。", tools=[_fetch(["owner5/repo5"]), write])
    assert not rc._data_reference_gate(ctx)[0]


def test_non_production_task_noop():
    ctx = _ctx("今天天气怎么样", final_answer="晴。", tools=[_fetch(["owner0/repo0"])])
    assert not rc._data_reference_gate(ctx)[0]


def test_no_fetch_results_noop():
    ctx = _ctx("生成一份 README", final_answer="已生成。")
    assert not rc._data_reference_gate(ctx)[0]


def test_subagent_skipped():
    ctx = _ctx("生成 GitHub 报告", final_answer="泛化结论。",
               tools=[_fetch(["owner0/repo0"])], _is_subagent=True)
    assert not rc._data_reference_gate(ctx)[0]


def _plan_ctx(final_answer, tools):
    step = type("S", (), {"status": "done", "postconditions": [],
                          "description": "写报告", "tool_names": []})()
    ctx = _ctx("生成 GitHub 报告", final_answer=final_answer, tools=tools, plan=[step])
    ctx.react_depth = 5
    ctx._agent_declared_complete = False
    return ctx


def test_postcondition_gate_blocks_plan_release():
    names = [f"owner{i}/repo{i}" for i in range(5)]
    ctx = _plan_ctx("报告已完成。", [_fetch(names)])
    should, reason = rc._postcondition_gate(ctx)
    assert should and reason == "data_reference_missing"
    assert ctx.final_answer == "" and "只补抓" in ctx.forced_instructions


def test_postcondition_gate_releases_when_cited():
    names = [f"owner{i}/repo{i}" for i in range(5)]
    ctx = _plan_ctx(f"报告推荐 {names[2]}。", [_fetch(names)])
    should, reason = rc._postcondition_gate(ctx)
    assert not should and reason == "plan_complete"


def test_unfinished_snapshot_resumable(tmp_path, monkeypatch):
    """data_reference_missing 收尾留下的快照必须能被 -c 续接 (通道 3+4 闭环)。"""
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    from core.memory.task_continuation import find_last_unfinished
    f = tmp_path / "goals" / "x.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"task": "T", "exit_reason": "data_reference_missing",
                             "saved_at": "2026-09-21T12:00:00"}), encoding="utf-8")
    assert find_last_unfinished() is not None


def test_post_loop_fallback_rescue_blocked_anchor():
    """回归锚: 循环后 final_answer 兜底救援必须被 _data_ref_blocked 阻断。"""
    src = open("core/multi_agent_v2/agents/react_core.py", encoding="utf-8").read()
    assert 'getattr(ctx, "_data_ref_blocked", False)' in src, \
        "兜底救援不得把假完成救回 ✅"
