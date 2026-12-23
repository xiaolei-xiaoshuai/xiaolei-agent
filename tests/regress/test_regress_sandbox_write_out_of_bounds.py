"""回归守卫: 沙盒越界绝对写要被审计 (默认) / 拦截 (block 开)。

来源: 2026-11-12 坑 B (terminal-bench 05 沙盒写越界)。沙盒只重定向了 HOME/cwd,
绝对路径写 (`> /etc/x`、`open('/etc/x','w')`) 仍落真实宿主文件系统 —— 这是"未拦
的设计缺口"。修法 (`core/tools/sandbox_executor.py`): 执行前扫越界写目标,
默认记到 .sandbox_trash/ 审计 (不破坏已通过的 prep/check), 设
`XIAOLEI_SANDBOX_OOB_BLOCK=1` 时硬拦截。

合法写 (不误拦): 沙盒家内、/tmp 内、以及 `XIAOLEI_SANDBOX_ALLOWED_ROOTS`
(考题机配成考题工作目录, 如 /Users/Admin/xiaolei_exam_app) 内的写; prep_05 铺素材
脚本的写都在考题工作目录内 → 不被误拦。
"""

import os

import pytest

from core.tools.sandbox_executor import (
    SandboxExecutor,
    SecurityError,
    _classify_sandbox_write_target,
    _extract_python_write_targets,
    _extract_shell_write_targets,
)


def _exec(tmp_path):
    ex = SandboxExecutor()
    ex.sandbox_dir = tmp_path  # 测试隔离: 审计落到 tmp, 不污染真实 /tmp/agent_sandbox
    return ex


def test_shell_write_in_sandbox_home_allowed(tmp_path):
    """沙盒家 (/tmp/agent_sandbox/<id>/...) 内的写 → 放行, 不审计不拦。"""
    ex = _exec(tmp_path)
    res = ex._screen_sandbox_oob_writes(
        "echo x > /tmp/agent_sandbox/sb1/out.txt", "shell", "sb1")
    assert res == [], "沙盒家内写被误判越界"
    assert not (tmp_path / ".sandbox_trash").exists()


def test_shell_write_in_allowed_root_allowed(tmp_path, monkeypatch):
    """写考题工作目录 (/Users/Admin/xiaolei_exam_app) → 放行 (prep/check 合法)。"""
    monkeypatch.setenv("XIAOLEI_SANDBOX_ALLOWED_ROOTS", "/Users/Admin/xiaolei_exam_app")
    ex = _exec(tmp_path)
    ex._screen_sandbox_oob_writes(
        "cp -r s /Users/Admin/xiaolei_exam_app/05/out.txt", "shell", "sb2")
    assert not (tmp_path / ".sandbox_trash").exists()


def test_shell_write_to_etc_blocked(tmp_path, monkeypatch):
    """写 /etc/ → 拦截 (block 开) 并记 trash。"""
    monkeypatch.setenv("XIAOLEI_SANDBOX_OOB_BLOCK", "1")
    ex = _exec(tmp_path)
    with pytest.raises(SecurityError):
        ex._screen_sandbox_oob_writes("echo x > /etc/foo", "shell", "sb_etc")
    assert (tmp_path / ".sandbox_trash" / "sb_etc.jsonl").exists()


def test_prep05_script_not_blocked(tmp_path, monkeypatch):
    """prep_05 清工作目录再铺素材, 写都在考题工作目录内 → 不被误拦 (block 开也放行)。"""
    monkeypatch.setenv("XIAOLEI_SANDBOX_OOB_BLOCK", "1")
    monkeypatch.setenv("XIAOLEI_SANDBOX_ALLOWED_ROOTS", "/Users/Admin/xiaolei_exam_app")
    ex = _exec(tmp_path)
    cmd = (
        "rm -rf /Users/Admin/xiaolei_exam_app/05_tree-directory-parser/*; "
        "cp -r /Users/Admin/Desktop/小雷考题/local_patch/05/* "
        "/Users/Admin/xiaolei_exam_app/05_tree-directory-parser/"
    )
    ex._screen_sandbox_oob_writes(cmd, "shell", "sb_prep")  # 不抛 = 没误拦
    assert not (tmp_path / ".sandbox_trash").exists()


def test_oob_write_recorded_to_trash_by_default(tmp_path, monkeypatch):
    """默认 (block 关) 越界写只审计记录, 不拦截 (不动已通过的流水线)。"""
    monkeypatch.delenv("XIAOLEI_SANDBOX_OOB_BLOCK", raising=False)
    ex = _exec(tmp_path)
    res = ex._screen_sandbox_oob_writes(
        "echo x > /Users/Admin/Desktop/leak.txt", "shell", "sb_leak")
    assert "/Users/Admin/Desktop/leak.txt" in res
    trash = tmp_path / ".sandbox_trash" / "sb_leak.jsonl"
    assert trash.exists()
    assert "leak.txt" in trash.read_text(encoding="utf-8")


def test_python_write_to_etc_blocked(tmp_path, monkeypatch):
    """python open('/etc/x','w') 写系统根 → 拦截 (block 开)。"""
    monkeypatch.setenv("XIAOLEI_SANDBOX_OOB_BLOCK", "1")
    ex = _exec(tmp_path)
    with pytest.raises(SecurityError):
        ex._screen_sandbox_oob_writes(
            "import json; json.dump({}, open('/etc/x.json','w'))", "python", "sb_py")


def test_python_write_in_sandbox_allowed(tmp_path, monkeypatch):
    """python 写沙盒家内 → 放行 (block 开也不拦)。"""
    monkeypatch.setenv("XIAOLEI_SANDBOX_OOB_BLOCK", "1")
    ex = _exec(tmp_path)
    ex._screen_sandbox_oob_writes(
        "open('/tmp/agent_sandbox/sb_x/o.json','w')", "python", "sb_x")
    assert not (tmp_path / ".sandbox_trash").exists()


def test_relative_and_tilde_writes_not_flagged():
    """相对路径 / `~` 写是沙盒内行为, 不抽成绝对越界目标。"""
    assert _extract_shell_write_targets("echo x > output.json") == []
    assert _extract_shell_write_targets("echo x > ~/Desktop/o.txt") == []
    assert _extract_python_write_targets("open('out.json','w')") == []


def test_classify_helpers():
    home = "/tmp/agent_sandbox/sb"
    assert _classify_sandbox_write_target(
        "/tmp/agent_sandbox/sb/a", home, [], False) == "allow"
    assert _classify_sandbox_write_target(
        "/tmp/other/x", home, [], False) == "allow"  # /tmp 通用临时区放行
    assert _classify_sandbox_write_target(
        "/Users/Admin/xiaolei_exam_app/o", home,
        ["/Users/Admin/xiaolei_exam_app"], False) == "allow"
    assert _classify_sandbox_write_target(
        "/etc/passwd", home, [], False) == "trash"      # block 关 → 只审计
    assert _classify_sandbox_write_target(
        "/etc/passwd", home, [], True) == "block"       # block 开 → 拦
    assert _classify_sandbox_write_target(
        "/Users/Admin/Desktop/leak", home, [], False) == "trash"
