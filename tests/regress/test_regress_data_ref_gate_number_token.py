"""回归: 数据引用门 number= 归一提取 + edit_file 证据面 + 拒收自复核放行 (2026-12-03 发现⑧)。

根因 (S1 t0 49 轮拒收空转, goal/loop 极限实测坐实):
  - GitHub Search 投影行 "1. number=23502 | title=…" (tool_registry.py `k=v` 用 " | " 连接)。
    `number` 不在 _DATA_ITEM_NAME_KEYS → 旧逻辑不剥前缀 → token 原样存成 "number=23502"
    进粘性缓存 → 交付物里的 "#23502"/"issues/23502" 全匹配不上 → 循环内拒收空转。
  - _deliverable_text 只认 content/new_text, 而 edit_file 实际参数是 old_string/new_string
    → agent 用 edit_file 把字面量补进交付物的自救对门不可见。

用户拍板哲学 (非一次性字符串补丁): 门拒收时按实际情况复核一遍 → 发现门自己判错就
放行并修门判据 → 修改记录 (统计) 写进报告。本守卫锁三条:
  2a 提取归一 ("number=23502" 额外注册 value "23502") + 证据面 (edit_file new_string)
  2b 拒收前自复核 (归一标识 + 交付物盘上现读; 命中即门误判放行 + gate_event 留痕)
  2c gate_event 记账 (misjudgment_self_release / rejected, 供 LoopManager 落账统计)

hermetic: SimpleNamespace ctx 鸭子 + tmp_path 落真文件走盘上证据, 不碰生产目录。
"""
from types import SimpleNamespace

from core.multi_agent_v2.agents import react_core as rc


def _number_proj_text(nums):
    """GitHub Search 投影行: 'N. number=23502 | title=…'。"""
    lines = [f"[JSON 投影] 字段 'items' 共 {len(nums)} 条，展示前 {len(nums)} 条"]
    for i, n in enumerate(nums, 1):
        lines.append(f"{i}. number={n} | title=uv {n} crash")
    return "\n".join(lines)


def _ctx(task, final_answer="", tools=(), **over):
    ns = SimpleNamespace(
        task_description=task,
        tool_results=list(tools),
        final_answer=final_answer,
        exit_reason="",
        _is_subagent=False,
        forced_instructions="",
    )
    for k, v in over.items():
        setattr(ns, k, v)
    return ns


def _number_fetch(nums):
    return {
        "tool_call": {"name": "fetch_url",
                      "arguments": {"url": "https://api.github.com/search/issues?q=uv"}},
        "success": True,
        "result": {"ok": True, "data": _number_proj_text(nums)},
    }


def _write(path, content):
    return {
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": content}},
        "success": True,
        "result": {"ok": True, "data": "w"},
    }


def _edit(path, new_string):
    return {
        "tool_call": {"name": "edit_file",
                      "arguments": {"path": path, "old_string": "x",
                                     "new_string": new_string}},
        "success": True,
        "result": {"ok": True, "data": "e"},
    }


# ── 2a 提取归一 ─────────────────────────────────────────────────────────────


def test_number_token_value_extracted():
    """'number=23502' 剥 key= 前缀失败 (number 不在已知元组) → 旧逻辑存整串;
    归一后额外把 value '23502' 也注册, 纯数值可被子串命中。"""
    ctx = _ctx("t", tools=[_number_fetch([23502, 23519])])
    names = rc._extract_fetched_item_names(ctx)
    assert "number=23502" in names, "旧整串 token 必须保留 (行为不回归): %s" % names
    assert "23502" in names, "value 本身必须被归一注册: %s" % names
    assert "23519" in names, "每个编号的 value 都要注册: %s" % names


def test_non_numeric_unknown_key_keeps_whole_token():
    """非数值未知 key (code=abc123) 旧行为保留: 整串 token 仍在 (value 也注册, 是超集)。"""
    lines = "[JSON 投影] 共 1 条\n1. code=abc123 | desc=whatever"
    tools = [{"tool_call": {"name": "fetch_url", "arguments": {}}, "success": True,
              "result": {"ok": True, "data": lines}}]
    names = rc._extract_fetched_item_names(_ctx("t", tools=tools))
    assert "code=abc123" in names, "未知 key 的整串 token 不得丢失: %s" % names


# ── 2a 证据面: 交付物含编号 → 放行 (主匹配) ─────────────────────────────────


def test_deliverable_cites_hash_number_passes():
    """final_answer 写 '#23502' → 归一 '23502' 被主匹配 _hit 子串命中 → 放行。"""
    ctx = _ctx("生成 GitHub issue 报告",
                final_answer="记录 #23502 uv crash, 见 issues/23502。",
                tools=[_number_fetch([23502])])
    blocked, _ = rc._data_reference_gate(ctx)
    assert not blocked, "#23502 / issues/23502 必须命中归一 '23502'"
    assert ctx._data_ref_blocked is False


def test_edit_file_new_string_counts_as_evidence():
    """edit_file 的 new_string 进证据面 (旧口径只认 content/new_text) → agent 用
    edit_file 把编号补进交付物即对门可见。"""
    path = "/tmp/never_written_report.md"
    ctx = _ctx("生成 GitHub issue 报告", final_answer="",
                tools=[_number_fetch([23502]), _edit(path, "新增条目 #23502 uv crash")])
    blocked, _ = rc._data_reference_gate(ctx)
    assert not blocked, "edit_file new_string 里的 #23502 必须被当成交付物证据"


# ── 2b 拒收时自复核 (盘上现读) ──────────────────────────────────────────────


def test_self_release_when_number_on_disk(tmp_path):
    """交付物文本 (工具参数) 没编号, 但盘上真文件写进了 23502 → 门误判, 自复核放行
    并记一条 misjudgment_self_release gate_event。"""
    f = tmp_path / "report.md"
    f.write_text("#23502 uv crash 已复核\n", encoding="utf-8")
    # 工具参数 content 是压缩后的旧写入 (无编号), 盘上才是真身
    ctx = _ctx("生成 GitHub issue 报告", final_answer="已复查，无新增条目",
                tools=[_number_fetch([23502]), _write(str(f), "（旧写入，无编号）")])
    blocked, _ = rc._data_reference_gate(ctx)
    assert not blocked, "盘上真身含 23502 → 门误判, 必须放行"
    assert ctx._data_ref_blocked is False
    evs = ctx._gate_events
    assert evs and evs[-1].get("kind") == "misjudgment_self_release", \
        "自复核放行必须记 gate_event: %s" % evs
    assert "23502" in evs[-1].get("ids_sample", []), evs[-1]


def test_reject_when_number_nowhere(tmp_path):
    """交付物文本无编号、盘上也没有 → 照旧拦死不误放, 记 rejected gate_event。"""
    f = tmp_path / "report.md"
    f.write_text("复查结论：无新增条目。\n", encoding="utf-8")
    ctx = _ctx("生成 GitHub issue 报告", final_answer="已复查，无新增条目",
                tools=[_number_fetch([23502]), _write(str(f), "复查结论：无新增条目。")])
    blocked, _ = rc._data_reference_gate(ctx)
    assert blocked, "盘上也没有编号 → 不得误放"
    assert ctx._data_ref_blocked is True
    assert ctx.exit_reason == "data_reference_missing", "拦截后必须判'未完成'"
    evs = ctx._gate_events
    assert evs and evs[-1].get("kind") == "rejected", "末次拒收必须记 gate_event: %s" % evs


def test_sticky_cache_kv_normalized_on_merge():
    """旧式粘性缓存残留未归一的 'number=23502' → 合并时剥 key=digits 前缀, 防再误拦。"""
    ctx = _ctx("生成 GitHub issue 报告", final_answer="记录 23502。",
                tools=[], _data_ref_names_cache=["number=23502"])
    # 缓存里残留 "number=23502", 本轮 fetch 为空; 归一后 "23502" 应进 names,
    # final_answer 的 "23502" 命中 → 放行 (不误拦)
    blocked, _ = rc._data_reference_gate(ctx)
    assert not blocked, "粘性缓存的 key=digits 必须归一, 不得再误拦: %s" % ctx._data_ref_names_cache
    assert "23502" in ctx._data_ref_names_cache


# ── 2b/2c 释放点: _postcondition_gate ──────────────────────────────────────


def _plan_ctx(final_answer, tools):
    step = type("S", (), {"status": "done", "postconditions": [],
                          "description": "写报告", "tool_names": []})()
    ctx = _ctx("生成 GitHub issue 报告", final_answer=final_answer, tools=tools, plan=[step])
    ctx.react_depth = 5
    ctx._agent_declared_complete = False
    return ctx


def test_postcondition_release_via_self_verification(tmp_path):
    """误判放行在 _postcondition_gate 释放点 → plan_complete 而非 data_reference_missing。"""
    f = tmp_path / "report.md"
    f.write_text("#23502 uv crash 已复核\n", encoding="utf-8")
    ctx = _plan_ctx("已复查。", [_number_fetch([23502]), _write(str(f), "（旧写入，无编号）")])
    should, reason = rc._postcondition_gate(ctx)
    assert not should and reason == "plan_complete", \
        "盘上真身含编号 → 自复核放行, 不得判 data_reference_missing: %s" % reason


def test_postcondition_rejects_when_nowhere(tmp_path):
    """负向: 盘上也没编号 → 释放点仍拦 data_reference_missing。"""
    f = tmp_path / "report.md"
    f.write_text("复查结论：无新增条目。\n", encoding="utf-8")
    ctx = _plan_ctx("已复查。", [_number_fetch([23502]), _write(str(f), "复查结论：无新增条目。")])
    should, reason = rc._postcondition_gate(ctx)
    assert should and reason == "data_reference_missing", reason


# ── 2c gate_event 记账 (LoopManager 落账消费端) ────────────────────────────


def test_gate_event_capped_and_snapshot(tmp_path):
    """_append_gate_event: rejected 只留末次快照 (49 轮不灌满), 其它追加, 全池 ≤50。"""
    ctx = _ctx("生成 GitHub issue 报告", tools=[])
    rc._append_gate_event(ctx, {"kind": "rejected", "ts": 1.0, "ids_sample": ["a"]})
    rc._append_gate_event(ctx, {"kind": "rejected", "ts": 2.0, "ids_sample": ["b"]})
    # 两条 rejected → 末次快照, 池里只有一条
    assert len(ctx._gate_events) == 1 and ctx._gate_events[0]["ts"] == 2.0
    rc._append_gate_event(ctx, {"kind": "misjudgment_self_release", "ts": 3.0,
                                "ids_sample": ["c"]})
    # misjudgment 追加
    assert len(ctx._gate_events) == 2
    # 灌 60 条 rejected 看末次快照 + 上限
    for i in range(60):
        rc._append_gate_event(ctx, {"kind": "rejected", "ts": i})
    assert len(ctx._gate_events) <= 51, "末次快照 + 其它事件, 全池须有界"


def test_collect_output_evidence_surfaces_gate_events(tmp_path, monkeypatch):
    """_collect_output_evidence 把 gate_events/gate_stats 透传进 result (**_oe 展开)。"""
    ctx = _ctx("生成 GitHub issue 报告", tools=[])
    rc._append_gate_event(ctx, {"kind": "rejected", "ts": 1.0, "ids_sample": ["a"]})
    rc._append_gate_event(ctx, {"kind": "misjudgment_self_release", "ts": 2.0,
                                "ids_sample": ["b"]})
    out = rc._collect_output_evidence(ctx)
    assert out.get("gate_events"), "有门事件时 result 必须带 gate_events: %s" % out.keys()
    stats = out.get("gate_stats") or {}
    assert stats.get("rejected") == 1 and stats.get("misjudgment_self_release") == 1
    # 无门事件时不挂键 (仿 tool_timeouts 白名单口径)
    empty = rc._collect_output_evidence(_ctx("生成报告", tools=[]))
    assert "gate_events" not in empty, "无门事件不得挂空键: %s" % empty.keys()


if __name__ == "__main__":
    import sys
    sys.exit(__import__("pytest").main([__file__, "-v"]))
