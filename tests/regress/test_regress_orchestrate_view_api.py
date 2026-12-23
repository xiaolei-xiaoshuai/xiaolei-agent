"""回归守卫: api/extensions.py 的 list_orchestrate() — 账本重建 orchestrate DAG (2026-10-24).

## 契约（本文件锁死）

GET /api/extensions/orchestrate 背后的 list_orchestrate(limit)：
1. 数据源 = 会话账本 role=tool 且 tool=orchestrate 行（跨 user 目录, 近 2 个月文件,
   同 dashboard 口径）; 节点 = 结果块 `<task id=".." state="..">` 正则解析;
   **账本未落 deps → edges=[] 如实给空, 不猜拓扑**;
2. runs 按 ts 降序; 每 run: ts/session_id/task(≤200)/success/tasks(id/state/summary≤4000, 截断带 …)/edges;
3. 坏行/非 orchestrate 行/无 "orchestrate" 子串的廉价预筛 → 全跳过不炸;
4. 无记录 → has_data=False + note（前端回退样例拓扑）; 缺账本根 → 同降级不炸;
5. limit 生效（降序截取）。

全 hermetic: HISTORY_ROOT monkeypatch 到 tmp, 不碰生产账本。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import api.extensions as ext


def _line(role, tool=None, ts="2026-10-20T10:00:00", **kw):
    d = {"ts": ts, "role": role, "session_id": "s-1"}
    if tool:
        d["tool"] = tool
    d.update(kw)
    return json.dumps(d, ensure_ascii=False)


def _write_ledger(root: Path, lines):
    d = root / "u1"
    d.mkdir(parents=True, exist_ok=True)
    (d / "2026-10.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_reconstructs_runs_desc_order(tmp_path, monkeypatch):
    import core.memory.conversation_ledger as ledger

    long_body = "任务总结：" + "长" * 4200  # 2026-10-24 迁移: summary 上限 200→4000 (节点详情「查看全文」), 拉到线上验截断
    lines = [
        "this is not json {",                                   # 坏行 → 跳过
        _line("user", ts="2026-10-01T09:00:00", content="orchestrate 一下"),  # 非 tool → 不计数
        _line("tool", tool="read_file", ts="2026-10-02T09:00:00",
              content="orchestrate 出现在正文里", tool_success=True),         # 别的工具 → 不计数
        _line("tool", tool="orchestrate", ts="2026-10-05T09:00:00", task="分析 A",
              tool_success=False,
              content='❌ {"success": false, "output": "<orchestration-results>\n'
                      '  <task id="c1" state="completed">甲章摘要正文</task>\n'
                      '  <task id="c2" state="error">乙章没跑完</task>\n'
                      '</orchestration-results>"}'),
        _line("tool", tool="orchestrate", ts="2026-10-20T10:00:00", task="分析 B",
              tool_success=True,
              content='✅ {"success": true, "output": "<orchestration-results>\n'
                      f'  <task id="t1" state="completed">{long_body}</task>\n'
                      '</orchestration-results>"}'),
    ]
    _write_ledger(tmp_path, lines)
    monkeypatch.setattr(ledger, "HISTORY_ROOT", tmp_path)

    out = ext.list_orchestrate(limit=3)
    assert out["has_data"] is True
    runs = out["runs"]
    assert [r["ts"] for r in runs] == ["2026-10-20T10:00:00", "2026-10-05T09:00:00"]  # 降序
    newest = runs[0]
    assert newest["success"] is True and newest["task"] == "分析 B"
    assert newest["edges"] == []                       # 账本无 deps → 如实给空
    t1 = newest["tasks"][0]
    assert t1["id"] == "t1" and t1["state"] == "completed"
    assert len(t1["summary"]) == 4001 and t1["summary"].endswith("…")   # summary 截 4000 + …（2026-10-24 由 200 迁移）
    older = runs[1]
    assert older["success"] is False and older["session_id"] == "s-1"
    assert [t["state"] for t in older["tasks"]] == ["completed", "error"]
    assert older["tasks"][0]["summary"].startswith("甲章摘要正文")  # 短正文原样（上限内不截）


def test_limit_truncates(tmp_path, monkeypatch):
    import core.memory.conversation_ledger as ledger

    _write_ledger(tmp_path, [
        _line("tool", tool="orchestrate", ts="2026-10-20T10:00:00",
              content="<task id=\"a\" state=\"completed\">A</task>"),
        _line("tool", tool="orchestrate", ts="2026-10-21T10:00:00",
              content="<task id=\"b\" state=\"error\">B</task>"),
    ])
    monkeypatch.setattr(ledger, "HISTORY_ROOT", tmp_path)
    assert len(ext.list_orchestrate(limit=1)["runs"]) == 1
    assert ext.list_orchestrate(limit=1)["runs"][0]["ts"] == "2026-10-21T10:00:00"


def test_no_records_degrades_with_note(tmp_path, monkeypatch):
    import core.memory.conversation_ledger as ledger

    _write_ledger(tmp_path, [_line("user", content="只聊了天")])
    monkeypatch.setattr(ledger, "HISTORY_ROOT", tmp_path)
    out = ext.list_orchestrate(limit=3)
    assert out["has_data"] is False and out["runs"] == [] and out.get("note")


def test_missing_history_root_does_not_crash(tmp_path, monkeypatch):
    import core.memory.conversation_ledger as ledger

    monkeypatch.setattr(ledger, "HISTORY_ROOT", tmp_path / "no_such_dir")
    out = ext.list_orchestrate(limit=3)
    assert out["has_data"] is False and out["runs"] == []


def test_declared_parsed_from_tool_args(tmp_path, monkeypatch):
    """2026-10-25: tool_args tasks= 段 → declared 声明集（前端"声明但未执行"幽灵补位源）。

    现场: replay 6d894b0c 模型没传 deps（tool_args='tasks=A;B' 无边段），B 因 A
    失败被编排门拦下没执行 → 账本既无 B 执行行也无边 → 图里 B 彻底不可见。
    声明集让前端把 B 补位成幽灵节点。
    """
    import core.memory.conversation_ledger as ledger

    _write_ledger(tmp_path, [
        # 只有 A 的执行行; B 声明了但没执行（无 deps 段）
        _line("tool", tool="orchestrate", ts="2026-10-25T09:18:46",
              tool_success=False, tool_args="tasks=A;B",
              content='<orchestration-results>\n  <task id="A" state="error">A 未完成</task>\n</orchestration-results>'),
        # deps 段 + 重复 id 容忍: c2<-c1 与 c3<-c1,c2 都引用 c1, declared 保序去重
        _line("tool", tool="orchestrate", ts="2026-10-25T09:20:00",
              tool_success=True, tool_args="tasks=c1;c2<-c1;c3<-c1,c2",
              content='<task id="c1" state="completed">ok</task>'),
    ])
    monkeypatch.setattr(ledger, "HISTORY_ROOT", tmp_path)
    runs = {r["ts"]: r for r in ext.list_orchestrate(limit=10)["runs"]}
    assert runs["2026-10-25T09:18:46"]["declared"] == ["A", "B"]
    assert [t["id"] for t in runs["2026-10-25T09:18:46"]["tasks"]] == ["A"]  # 只有 A 有执行行
    assert runs["2026-10-25T09:20:00"]["declared"] == ["c1", "c2", "c3"]
    # 老账本无 tool_args → declared 空（前端不补位, 同 edges=[] 降级口径）
    _write_ledger(tmp_path, [_line("tool", tool="orchestrate", ts="2026-10-26T00:00:00",
                                   content="<task id=\"x\" state=\"completed\">x</task>")])
    out = ext.list_orchestrate(limit=10)
    oldest = max(out["runs"], key=lambda r: r["ts"])
    assert oldest["declared"] == []
