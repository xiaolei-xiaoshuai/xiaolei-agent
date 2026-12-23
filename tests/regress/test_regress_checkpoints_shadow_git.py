"""回归守卫：Checkpoints 影子 git（2026-11-26，对标 OMB server/checkpoints.ts）。

红线：绝不碰用户 .git / 排除垃圾目录 / best-effort / restore 需二次确认。
所有测试用 tmp_path（XIAOLEI_STATE_DIR 覆盖），不写生产目录。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core.services import checkpoints


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(state))
    return state, work


def test_shadow_repo_never_touches_user_git(sandbox):
    state, work = sandbox
    (work / ".git").mkdir()
    (work / ".git" / "HEAD").write_text("fake user repo", encoding="utf-8")
    row = checkpoints.snapshot("sid-1", str(work), label="first")
    assert row is not None
    # 用户 .git 原样
    assert (work / ".git" / "HEAD").read_text(encoding="utf-8") == "fake user repo"
    # 影子仓库在 state 下，与用户 .git 不同路径
    assert checkpoints._repo("sid-1").resolve() != (work / ".git").resolve()
    assert checkpoints._repo("sid-1").exists()


def test_snapshot_and_list_roundtrip(sandbox):
    state, work = sandbox
    (work / "a.txt").write_text("v1", encoding="utf-8")
    r1 = checkpoints.snapshot("sid-2", str(work), label="v1")
    (work / "a.txt").write_text("v2", encoding="utf-8")
    r2 = checkpoints.snapshot("sid-2", str(work), label="v2")
    assert r1 and r2 and r1["id"] != r2["id"]
    rows = checkpoints.list_checkpoints("sid-2")
    assert len(rows) == 2
    assert rows[0]["id"] == r2["id"]  # 新→旧


def test_excludes_junk_dirs(sandbox):
    state, work = sandbox
    (work / "a.txt").write_text("keep", encoding="utf-8")
    (work / "node_modules").mkdir()
    (work / "node_modules" / "huge.js").write_text("x" * 100, encoding="utf-8")
    (work / "__pycache__").mkdir()
    (work / "__pycache__" / "a.pyc").write_text("x", encoding="utf-8")
    row = checkpoints.snapshot("sid-3", str(work))
    assert row is not None
    r = checkpoints._run_git("sid-3", work, ["ls-files"])
    files = r.stdout.splitlines()
    assert "a.txt" in files
    assert not any("node_modules" in f for f in files)
    assert not any("__pycache__" in f for f in files)


def test_diff_reports_changes(sandbox):
    state, work = sandbox
    (work / "a.txt").write_text("v1", encoding="utf-8")
    row = checkpoints.snapshot("sid-4", str(work))
    (work / "a.txt").write_text("v2", encoding="utf-8")
    d = checkpoints.diff("sid-4", row["id"], str(work))
    assert d["ok"] is True
    assert any("a.txt" in ln for ln in d["lines"])


def test_restore_brings_back_tracked_file(sandbox):
    state, work = sandbox
    (work / "a.txt").write_text("v1", encoding="utf-8")
    row = checkpoints.snapshot("sid-5", str(work))
    (work / "a.txt").write_text("v2", encoding="utf-8")
    assert checkpoints.restore("sid-5", row["id"], str(work)) is True
    assert (work / "a.txt").read_text(encoding="utf-8") == "v1"


def test_restore_does_not_clean_new_files(sandbox):
    state, work = sandbox
    (work / "a.txt").write_text("v1", encoding="utf-8")
    row = checkpoints.snapshot("sid-6", str(work))
    (work / "new.txt").write_text("new", encoding="utf-8")
    checkpoints.restore("sid-6", row["id"], str(work))
    assert (work / "new.txt").exists()  # 保守：不删新文件


def test_best_effort_no_repo_returns_none(sandbox):
    state, work = sandbox
    assert checkpoints.list_checkpoints("no-such") == []
    assert checkpoints.diff("no-such", "abc", str(work))["ok"] is False
    assert checkpoints.restore("no-such", "abc", str(work)) is False


def test_react_core_hook_is_env_gated_and_best_effort():
    src = (ROOT / "core/multi_agent_v2/agents/react_core.py").read_text(encoding="utf-8")
    ast.parse(src)
    assert "XIAOLEI_CHECKPOINTS" in src
    assert "from core.services.checkpoints import snapshot as _ckpt_snapshot" in src


def test_cli_command_wired():
    parser_src = (ROOT / "cli/command_parser.py").read_text(encoding="utf-8")
    ast.parse(parser_src)
    assert '"/checkpoint": CommandType.CHECKPOINT' in parser_src
    cli_src = (ROOT / "cli/enhanced_cli.py").read_text(encoding="utf-8")
    assert "CommandType.CHECKPOINT: lambda: handle_checkpoint" in cli_src


def test_rest_route_wired():
    ast.parse((ROOT / "api/routes/checkpoints.py").read_text(encoding="utf-8"))
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "checkpoints_router" in main_src
    assert "confirm:true" in (ROOT / "api/routes/checkpoints.py").read_text(encoding="utf-8")
