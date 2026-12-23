# tests/regress/test_regress_ui_tool_steps.py
"""回归守卫: UI 单会话工具步骤端点（任务#2, 2026-10-25）。

信任模式 run_unified 零事件流 → 前端 done 后 GET /api/sessions/{sid}/tool-steps
拉账本 role=tool 行回放运行步骤。本文件锁:
1. extensions.list_tool_steps 按 session_id 过滤 + 保序 + 字段截断
   （args_digest 120 / output_digest 200）; 非 tool 行 / 他会话行 / 坏行 全不混入;
2. 账本根缺失 → []（不抛）; 超 limit 取最近 N 条;
3. 路由 session_tool_steps 透传同实现（薄包装）。
风格: monkeypatch core.memory.conversation_ledger.HISTORY_ROOT 到 tmp（函数内
import 每次取值, 打源模块属性即生效; 不碰生产 ~/.xiaolei）。
"""

import json

import core.memory.conversation_ledger as ledger_mod
from api import extensions
from api.routes import session_adapter


def _write_ledger(root, user: str, rows) -> None:
    d = root / user
    d.mkdir(parents=True, exist_ok=True)
    f = d / "2026-10.jsonl"
    with f.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def test_tool_steps_filter_by_session_and_order(tmp_path, monkeypatch):
    rows = [
        {"role": "user", "content": "hi", "session_id": "s1", "ts": 1},
        {"role": "tool", "tool": "read_file", "tool_success": True, "tool_args": "path=a/b", "content": "文件内容", "session_id": "s1", "ts": 2},
        {"role": "tool", "tool": "execute_shell", "tool_success": False, "tool_args": "pytest -x", "content": "FAILED", "session_id": "s1", "ts": 3},
        {"role": "tool", "tool": "write_file", "tool_success": True, "tool_args": "p=c", "content": "ok", "session_id": "OTHER", "ts": 4},
        "这行是坏 JSON {{{",
    ]
    root = tmp_path / "history"
    _write_ledger(root, "default_user", rows)
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", root)

    out = extensions.list_tool_steps("s1")
    assert [s["tool"] for s in out] == ["read_file", "execute_shell"], "只收本会话 tool 行, 且保持账本追加序"
    assert out[0]["ok"] is True and out[1]["ok"] is False
    assert out[0]["args_digest"] == "path=a/b"
    assert out[0]["output_digest"] == "文件内容"


def test_digest_truncation_caps(tmp_path, monkeypatch):
    root = tmp_path / "h"
    _write_ledger(
        root, "u",
        [{"role": "tool", "tool": "t", "tool_args": "x" * 500, "content": "y" * 500, "session_id": "s1"}],
    )
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", root)
    out = extensions.list_tool_steps("s1")
    assert len(out[0]["args_digest"]) == 120
    assert len(out[0]["output_digest"]) == 200


def test_missing_root_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", tmp_path / "不存在的目录")
    assert extensions.list_tool_steps("s1") == []


def test_limit_keeps_most_recent(tmp_path, monkeypatch):
    root = tmp_path / "h"
    _write_ledger(
        root, "u",
        [{"role": "tool", "tool": f"t{i}", "session_id": "s1"} for i in range(10)],
    )
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", root)
    out = extensions.list_tool_steps("s1", limit=3)
    assert [s["tool"] for s in out] == ["t7", "t8", "t9"], "超 limit 取最近 N 条（执行序尾部）"


def test_route_passthrough(tmp_path, monkeypatch):
    root = tmp_path / "h"
    _write_ledger(root, "u", [{"role": "tool", "tool": "read_file", "tool_success": True, "session_id": "s1"}])
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", root)
    out = session_adapter.session_tool_steps("s1")
    assert out == extensions.list_tool_steps("s1"), "路由必须是 list_tool_steps 的薄透传"
    assert isinstance(out, list) and out[0]["tool"] == "read_file"


# ── UI 轻引擎会话步库（state_dir()/ui_tool_steps/{sid}.jsonl, 2026-10-25 SSE 兜底）──
# 轻引擎不写 core 账本; SSE 静默断连丢 live 步骤后, session_adapter 在 tool_result
# 时已把完成步落此文件, /tool-steps 优先读它（有则不扫账本）。state_dir 由
# _hermetic_environment 重定向到临时目录（XIAOLEI_STATE_DIR）。

def test_ui_step_store_takes_priority_over_ledger(tmp_path, monkeypatch, _hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    store_dir = state_dir / "ui_tool_steps"
    store_dir.mkdir(parents=True, exist_ok=True)
    (store_dir / "s2.jsonl").write_text(
        json.dumps({"tool": "read_file", "ok": True, "args_digest": "path=x",
                    "output_digest": "内容", "ts": 1.0}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    # 同 sid 也塞一条账本行 → 步库在则应只返步库, 不混入账本
    root = tmp_path / "h2"
    _write_ledger(root, "u", [{"role": "tool", "tool": "execute_shell", "tool_success": False, "session_id": "s2"}])
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", root)

    out = extensions.list_tool_steps("s2")
    assert [s["tool"] for s in out] == ["read_file"], "UI 步库存在时优先于账本扫描"
    assert out[0]["ok"] is True and out[0]["output_digest"] == "内容"


def test_corrupt_store_line_skipped(tmp_path, _hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    store_dir = state_dir / "ui_tool_steps"
    store_dir.mkdir(parents=True, exist_ok=True)
    (store_dir / "s4.jsonl").write_text(
        "坏 JSON {{{\n"
        + json.dumps({"tool": "write_file", "ok": True, "args_digest": "p=c", "ts": 2.0}) + "\n"
        + json.dumps({"no_tool": 1}) + "\n",  # 缺 tool 字段 → 丢弃
        encoding="utf-8",
    )
    out = extensions.list_tool_steps("s4")
    assert [s["tool"] for s in out] == ["write_file"], "坏行 / 缺 tool 字段静默跳过"


def test_missing_store_falls_back_to_ledger(tmp_path, monkeypatch, _hermetic_environment):
    root = tmp_path / "h3"
    _write_ledger(root, "u", [{"role": "tool", "tool": "fetch_url", "tool_success": True, "session_id": "s5"}])
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", root)
    # s5 无步库文件 → 退回账本
    out = extensions.list_tool_steps("s5")
    assert [s["tool"] for s in out] == ["fetch_url"]


def test_adapter_append_tool_step_persists(tmp_path, _hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    session_adapter._append_tool_step("s6", {"tool": "read_file", "ok": True,
                                              "args_digest": "path=y", "output_digest": "d", "ts": 3.0})
    p = session_adapter._ui_tool_steps_file("s6")
    assert p.parent == state_dir / "ui_tool_steps", "步库落 state_dir()/ui_tool_steps/（hermetic 即时生效）"
    assert p.exists()
    row = json.loads(p.read_text(encoding="utf-8"))
    assert row["tool"] == "read_file" and row["ok"] is True


def test_adapter_append_failure_is_silent(tmp_path, _hermetic_environment):
    # 把 state_dir 指到一个「目录」而非可建子目录的位置 → mkdir 失败应静默不抛
    import pathlib
    blocker = tmp_path / "不是目录"
    blocker.write_text("x", encoding="utf-8")
    # ui_tool_steps 若撞上非目录则 open("a") 抛 → 必须被吞（绝不阻塞事件流）
    # 直接构造会失败的 sid：让父路径指向一个普通文件
    session_adapter._append_tool_step("ok", {"tool": "t", "ok": True})  # 正常路径不抛
    # 制造失败：临时 monkeypatch state_dir 到一个文件
    import core.paths as cp
    orig = cp.state_dir
    try:
        cp.state_dir = lambda: blocker  # 返回一个文件 → / "ui_tool_steps" 是文件路径, mkdir 抛
        session_adapter._append_tool_step("s7", {"tool": "t", "ok": True})  # 必须静默
    finally:
        cp.state_dir = orig
