# tests/regress/test_regress_workflow_runs_api.py
"""回归守卫: UI 取数端点 /extensions/workflow-runs（2026-10-25, cc-haha 只读画布数据层）。

根因/理由: Task #8 快照已落 state_dir()/workflow_runs/（js_workflow.persist_workflow_run），
但 UI 没有取数端点——编排画布只能画账本重建的 Python orchestrate，
拿不到 agent 写 JS 跑出来的 agent_graph（「可看不可改」画布的数据源缺了一整条取数腿）。

修法（api/extensions.py + api/routes/session_adapter.py）:
- extensions.list_workflow_runs(limit=5): 扫 state_dir()/workflow_runs/*.json,
  按文件名 ts 前缀数字降序（新→旧）取前 N 份, clamp 1-20;
  坏 json（解析失败 / 缺 agent_graph 键）静默跳过并计入 note;
  目录缺失/空 → has_data=False + note（降级不抛, 前端空态提示）;
  payload 原样透传 + path 字段（前端详情跳转）。
- 薄路由 GET /extensions/workflow-runs: 端点层 clamp 一次（max(1, min(limit, 20))）,
  结果原样回传（与 orchestrate 薄路由同构）。

风格: _hermetic_environment 重定向 state_dir()（生产 ~/.xiaolei 不碰）;
不真起 FastAPI app（薄路由是纯函数, 直接调用断言 clamp 语义）。
"""
import json

import core.paths
from api import extensions
from api.routes import session_adapter


def _mk_run(ts: int, label: str = "dag") -> None:
    d = core.paths.state_dir() / "workflow_runs"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{ts}_{label}.json"
    p.write_text(json.dumps({
        "ts": ts, "ts_iso": "2026-10-25T01:00:00", "label": label,
        "success": True, "error": "", "elapsed": 1.0, "agent_count": 2,
        "script": "export const meta = {};",
        "agent_graph": {"nodes": [{"label": "a", "status": "done"}], "edges": []},
        "phases": [], "model_records": {}, "budget": {}, "session_id": "ui-sid",
    }, ensure_ascii=False), encoding="utf-8")


def _mk_bad() -> None:
    d = core.paths.state_dir() / "workflow_runs"
    d.mkdir(parents=True, exist_ok=True)
    (d / "999_broken.json").write_text("{ not json", encoding="utf-8")
    (d / "998_notdict.json").write_text(json.dumps([1, 2]), encoding="utf-8")


def test_list_missing_dir_degrades(_hermetic_environment):
    out = extensions.list_workflow_runs()
    assert out["has_data"] is False and out["runs"] == []
    assert out["note"], "无数据必须给 note 说明原因（前端空态提示）"


def test_list_sorted_newest_first(_hermetic_environment):
    for ts in (100, 200, 300, 400):
        _mk_run(ts)
    out = extensions.list_workflow_runs(limit=3)
    assert [r["ts"] for r in out["runs"]] == [400, 300, 200], "新→旧, 取前 limit 份"
    assert all("/workflow_runs/" in r["path"] and r["path"].endswith(".json") for r in out["runs"]), "payload 必须带快照全路径 path"
    assert out["has_data"] is True


def test_list_bad_json_silently_skipped(_hermetic_environment):
    _mk_run(500, "good")
    _mk_bad()
    out = extensions.list_workflow_runs(limit=20)
    assert [r["ts"] for r in out["runs"]] == [500], "坏快照静默跳过, 好快照照常返回"
    assert "2" in out["note"], "坏快照数量必须写进 note（前端可见）"


def test_route_clamps_limit(_hermetic_environment):
    _mk_run(100)
    _mk_run(200)
    assert [r["ts"] for r in session_adapter.extensions_workflow_runs(limit=99)["runs"]] == [200, 100]
    assert [r["ts"] for r in session_adapter.extensions_workflow_runs(limit=-5)["runs"]] == [200]


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
