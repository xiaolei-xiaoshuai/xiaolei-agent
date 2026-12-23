# tests/regress/test_regress_ui_tool_step_timing.py
"""回归守卫: UI 工具步耗时增强（2026-10-26 OMB 视觉移植批 3, additive）。

session_adapter._run_light 在 tool_call 帧记 step_started[cid] = time.time()，
tool_result 帧算 duration_ms（审批等待计入）, SSE 完成帧 + 落盘行都带
started_ts / duration_ms 两键（全 additive, 旧消费方与旧行格式不受影响）。
extensions.list_tool_steps: ①步库分支透传新字段（旧行缺键不炸）, ②ledger
回放分支 ts 保持原字符串, 另加可选 ts_epoch（解析失败不带键）。

锁 4 条:
1. _run_light 帧面: tool_call 帧带 started_ts(float); tool_result 帧带
   started_ts + duration_ms(int, >=0);
2. 落盘行: state_dir()/ui_tool_steps/{sid}.jsonl 行含两键（hermetic 即时生效）;
3. ①分支: 新行透传 started_ts/duration_ms; 旧格式行（无键）不炸且不带键;
4. ②分支: ledger 行 ts 保持原字符串; ISO 秒级 ts 出 ts_epoch, 非 ISO 不带键。
"""

import asyncio
import json

import core.memory.conversation_ledger as ledger_mod
from api import extensions
from api.routes import session_adapter


def _write_ledger(root, user: str, rows) -> None:
    d = root / user
    d.mkdir(parents=True, exist_ok=True)
    with (d / "2026-10.jsonl").open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


# ── ① 帧面 + ② 落盘: mock 轻引擎 run_agent 驱动 _run_light ──

def test_run_light_emits_timing_frames_and_persists(tmp_path, monkeypatch, _hermetic_environment):
    import pathlib
    import web_app.engine as eng

    async def fake_run_agent(history, max_rounds=8, model=None, approval=None, auto_approve=False):
        yield {"type": "tool_call", "id": "c1", "name": "read_file", "args": {"path": "a/b"}}
        yield {"type": "tool_result", "id": "c1", "name": "read_file", "output": "文件内容"}
        yield {"type": "done", "answer": "完成", "stopped": False}

    monkeypatch.setattr(eng, "run_agent", fake_run_agent)
    s = {"id": "s-timing", "messages": [{"role": "user", "content": "hi"}], "model": "default"}
    q: asyncio.Queue = asyncio.Queue()

    asyncio.run(session_adapter._run_light("s-timing", s, "default", "hi", q))

    frames = []
    while not q.empty():
        frames.append(q.get_nowait())
    tool_frames = [f for f in frames if f.get("type") == "tool"]
    assert len(tool_frames) == 2, f"应恰好 2 条 tool 帧（call + result）, 实得 {len(tool_frames)}"
    call, result = tool_frames
    assert isinstance(call.get("started_ts"), float) and call["started_ts"] > 0, "tool_call 帧带 started_ts"
    assert call.get("duration_ms") is None or "duration_ms" not in call, "进行中帧不算耗时"
    assert result.get("started_ts") == call["started_ts"], "完成帧回传同一基准时刻"
    assert isinstance(result.get("duration_ms"), int) and result["duration_ms"] >= 0, "完成帧 duration_ms 非负整数"

    # 落盘行带两键（state_dir 由 _hermetic_environment 重定向, 不碰 ~/.xiaolei）
    p = pathlib.Path(_hermetic_environment) / "ui_tool_steps" / "s-timing.jsonl"
    assert p.exists(), "tool_result 应把完成步落会话步库"
    row = json.loads(p.read_text(encoding="utf-8").splitlines()[0])
    assert row["tool"] == "read_file" and row["ok"] is True
    assert row.get("started_ts") == call["started_ts"]
    assert row.get("duration_ms") == result["duration_ms"]


def test_run_light_missing_cid_yields_none_duration(tmp_path, monkeypatch, _hermetic_environment):
    """cid 缺失（无 id 的 tool_result）→ duration_ms=None 不炸（键仍在, 值 null）。"""
    import web_app.engine as eng

    async def fake_run_agent(history, max_rounds=8, model=None, approval=None, auto_approve=False):
        yield {"type": "tool_result", "name": "bash", "output": "x"}  # 无 id
        yield {"type": "done", "answer": "ok", "stopped": False}

    monkeypatch.setattr(eng, "run_agent", fake_run_agent)
    s = {"id": "s-nocid", "messages": [{"role": "user", "content": "hi"}], "model": "default"}
    q: asyncio.Queue = asyncio.Queue()
    asyncio.run(session_adapter._run_light("s-nocid", s, "default", "hi", q))

    frames = [f for f in _drain(q) if f.get("type") == "tool"]
    assert frames and frames[0].get("started_ts") is None and frames[0].get("duration_ms") is None


def _drain(q: asyncio.Queue):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


# ── ③ ①分支透传 + 旧行不炸 ──

def test_ui_store_rows_pass_timing_and_old_rows_intact(tmp_path, _hermetic_environment):
    import pathlib
    store = pathlib.Path(_hermetic_environment) / "ui_tool_steps"
    store.mkdir(parents=True, exist_ok=True)
    (store / "s-old.jsonl").write_text(
        # 旧格式行（2026-10-26 之前落盘, 无耗时键）
        json.dumps({"tool": "read_file", "ok": True, "args_digest": "p=1", "output_digest": "d", "ts": 1.0}, ensure_ascii=False) + "\n"
        # 新格式行（带耗时）
        + json.dumps({"tool": "execute_shell", "ok": True, "args_digest": "pytest -x", "output_digest": "PASS",
                      "ts": 2.0, "started_ts": 1.5, "duration_ms": 430}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    out = extensions.list_tool_steps("s-old")
    assert [s["tool"] for s in out] == ["read_file", "execute_shell"]
    assert "started_ts" not in out[0] and "duration_ms" not in out[0], "旧行缺键不炸且不带键"
    assert out[1]["started_ts"] == 1.5 and out[1]["duration_ms"] == 430, "新行两键原样透传"


# ── ④ ②ledger 分支: ts 原字符串 + 可选 ts_epoch ──

def test_ledger_branch_keeps_ts_string_and_adds_optional_epoch(tmp_path, monkeypatch, _hermetic_environment):
    from datetime import datetime
    _write_ledger(
        tmp_path / "h",
        "u",
        [
            {"role": "tool", "tool": "read_file", "tool_success": True, "session_id": "s-led",
             "ts": "2026-10-24 12:00:00"},
            {"role": "tool", "tool": "execute_shell", "tool_success": False, "session_id": "s-led",
             "ts": 3},  # int ts（旧散目录形）→ 不出 ts_epoch, 不炸
        ],
    )
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", tmp_path / "h")
    out = extensions.list_tool_steps("s-led")
    assert len(out) == 2
    assert out[0]["ts"] == "2026-10-24 12:00:00", "ts 保持原 ISO 字符串（旧消费方无感）"
    assert abs(out[0].get("ts_epoch", 0) - datetime.fromisoformat("2026-10-24 12:00:00").timestamp()) < 1e-6
    assert "ts_epoch" not in out[1], "非 ISO ts 不带 ts_epoch 键"
