"""Checkpoints — turn 级影子 git 快照/回滚（对标 OpenMausBot `server/checkpoints.ts`）。

核心红线：**绝不碰用户的 .git**。每次操作都用 `GIT_DIR` / `GIT_WORK_TREE` 覆盖，
影子仓库落在 `data_path("checkpoints")/<sid>/repo.git`（XIAOLEI_STATE_DIR 可覆盖，
测试 hermetic）。排除 node_modules/.venv/__pycache__/dist/.git 等高频垃圾目录。
best-effort：git 不可用 / 仓库损坏一律降级返回 None/False，绝不影响主链路。

语义：
  - `snapshot()`：当前工作树全量提交一版（allow-empty），返回 checkpoint id（commit sha）。
  - `list()`：该会话已存的快照元信息（新→旧）。
  - `diff()`：某快照之后工作树相对它的变更（name-status）。
  - `restore()`：`git checkout <sha> -- .` 把**已跟踪文件**恢复到该快照；不 clean 新文件
    （比 OMB 更保守 —— 不删用户后来新建的文件）。调用方须自行确认（CLI 两步 arming）。

2026-11-26 落地。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.paths import data_path

logger = logging.getLogger(__name__)

_EXCLUDE = "\n".join([
    "node_modules/",
    ".venv/",
    "venv/",
    "__pycache__/",
    "*.pyc",
    "*.pyo",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
    ".git/",
    "dist/",
    "build/",
    "_gate_freshness_*/",
    ".codegraph.json",
    "*.log",
]) + "\n"

_META = "checkpoints.json"


def _ckpt_dir(sid: str) -> Path:
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in (sid or "default"))[:80]
    return data_path("checkpoints") / safe


def _repo(sid: str) -> Path:
    return _ckpt_dir(sid) / "repo.git"


def _meta_path(sid: str) -> Path:
    return _ckpt_dir(sid) / _META


def _git_env(sid: str, workdir: Path) -> Dict[str, str]:
    env = dict(os.environ)
    env["GIT_DIR"] = str(_repo(sid))
    env["GIT_WORK_TREE"] = str(workdir)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(sid: str, workdir: Path, args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(workdir), env=_git_env(sid, workdir),
        capture_output=True, text=True, timeout=60, check=False,
    )


def _ensure_repo(sid: str, workdir: Path) -> bool:
    repo = _repo(sid)
    try:
        if not (repo / "HEAD").exists():
            repo.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(
                ["git", "init", "--bare", "-q", str(repo)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if r.returncode != 0:
                logger.debug("checkpoint git init 失败: %s", r.stderr.strip())
                return False
        (repo / "info").mkdir(parents=True, exist_ok=True)
        (repo / "info" / "exclude").write_text(_EXCLUDE, encoding="utf-8")
        return True
    except Exception as e:
        logger.debug("checkpoint _ensure_repo 降级: %s", e)
        return False


def _load_meta(sid: str) -> List[Dict[str, Any]]:
    try:
        p = _meta_path(sid)
        if not p.exists():
            return []
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_meta(sid: str, rows: List[Dict[str, Any]]) -> None:
    try:
        p = _meta_path(sid)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except Exception as e:
        logger.debug("checkpoint meta 落盘失败: %s", e)


def snapshot(sid: str, workdir: Optional[str] = None, label: str = "") -> Optional[Dict[str, Any]]:
    """提交当前工作树一版快照；返回 {'id','label','ts','workdir'} 或 None。"""
    wd = Path(workdir or os.getcwd()).resolve()
    if not _ensure_repo(sid, wd):
        return None
    try:
        r = _run_git(sid, wd, ["add", "-A", "--", "."])
        if r.returncode != 0:
            logger.debug("checkpoint git add 失败: %s", r.stderr.strip())
            return None
        msg = (label or f"turn checkpoint {sid[:8]}").replace("\n", " ")[:120]
        r = _run_git(sid, wd, [
            "-c", "user.name=xiaolei-checkpoint", "-c", "user.email=checkpoint@local",
            "commit", "-q", "--allow-empty", "-m", msg,
        ])
        if r.returncode != 0:
            logger.debug("checkpoint git commit 失败: %s", r.stderr.strip())
            return None
        sha = _run_git(sid, wd, ["rev-parse", "HEAD"]).stdout.strip()
        if not sha:
            return None
        rows = _load_meta(sid)
        row = {
            "id": sha, "label": msg, "workdir": str(wd),
            "ts": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        }
        rows.insert(0, row)
        _save_meta(sid, rows[:100])
        return row
    except Exception as e:
        logger.debug("checkpoint snapshot 降级: %s", e)
        return None


def list_checkpoints(sid: str) -> List[Dict[str, Any]]:
    return _load_meta(sid)


def diff(sid: str, checkpoint_id: str, workdir: Optional[str] = None) -> Dict[str, Any]:
    """该快照之后工作树的变化（name-status）。"""
    wd = Path(workdir or os.getcwd()).resolve()
    if not (repo := _repo(sid)).exists():
        return {"ok": False, "note": "无影子仓库", "lines": []}
    try:
        r = _run_git(sid, wd, ["diff", "--name-status", checkpoint_id, "--"])
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        return {"ok": r.returncode == 0, "lines": lines, "note": r.stderr.strip()}
    except Exception as e:
        return {"ok": False, "lines": [], "note": str(e)}


def restore(sid: str, checkpoint_id: str, workdir: Optional[str] = None) -> bool:
    """把已跟踪文件恢复到该快照（不 clean 新文件，保守）。"""
    wd = Path(workdir or os.getcwd()).resolve()
    if not _repo(sid).exists():
        return False
    try:
        r = _run_git(sid, wd, ["checkout", checkpoint_id, "--", "."])
        if r.returncode != 0:
            logger.debug("checkpoint restore 失败: %s", r.stderr.strip())
            return False
        return True
    except Exception as e:
        logger.debug("checkpoint restore 降级: %s", e)
        return False


__all__ = ["snapshot", "list_checkpoints", "diff", "restore"]
