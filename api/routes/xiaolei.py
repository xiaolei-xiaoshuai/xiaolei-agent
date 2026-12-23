"""xiaolei.py — 网页端统一接入 ~/.xiaolei（2026-12-06 P0）。

目标：网页端与 CLI / 桌面端共用同一个用户态数据目录，不再各自为政。
所有路径走 core.paths.state_dir()（XIAOLEI_STATE_DIR 可覆盖，测试 hermetic），
不硬编码 ~/.xiaolei。

覆盖数据域：
- overview        全量清单（每个域的条目数 / 最近修改时间）
- model-selection 模型选择（GET/POST，与 CLI /model 同一入口：model_store + app_config）
- profiles        用户画像（facts / preferences，default_user 等）
- skills / plugins / plugin-state
- todos / plans / workflows / notes / goals
- sessions        会话文件（ui_sessions.json）
- env             API key 只列键名，绝不回传值

安全：只暴露 state_dir 内的文件；env 只回键名；不提供任意路径写。
"""
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/xiaolei", tags=["xiaolei"])


def _root() -> Path:
    from core.paths import state_dir

    return state_dir()


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def _dir_count(name: str) -> int:
    p = _root() / name
    if not p.is_dir():
        return 0
    return sum(1 for f in p.iterdir() if f.is_file())


def _mtime(name: str) -> float:
    p = _root() / name
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


# ── 全量概览 ──────────────────────────────────────────────────────────────

@router.get("/overview")
def overview():
    root = _root()
    dirs = ["profiles", "skills", "plugins", "plugins_disabled", "todos", "plans",
            "workflows", "workflow_runs", "goals", "notes", "memory", "history",
            "sessions", "subagent_sessions", "ui_tool_steps", "ui_group_messages",
            "projects", "knowledge_base", "vector_db", "truncated", "patches"]
    files = ["model_selection.json", "plugin_state.json", "ui_sessions.json",
             "ui_groups.json", "ui_bots.json", "servers.json", "devices.json",
             "mcp_web_servers.json", "target_window.json", "provider_billing_dead.json",
             "cli_history.txt", "session_standard.db", ".env"]
    return {
        "root": str(root),
        "dirs": {d: {"count": _dir_count(d), "mtime": _mtime(d)} for d in dirs},
        "files": {f: {"exists": (root / f).exists(), "mtime": _mtime(f)} for f in files},
        "ts": time.time(),
    }


# ── 模型选择（与 CLI /model 同一入口） ────────────────────────────────────

class ModelSelectionReq(BaseModel):
    model: str
    provider: str = ""


@router.get("/model-selection")
def get_model_selection():
    from core.engine.model_store import load_selection

    model, provider = load_selection()
    return {"model": model or "", "provider": provider, "display": model or "default"}


@router.post("/model-selection")
def set_model_selection(req: ModelSelectionReq):
    """写 model_selection.json + config/app_config.json 的 llm.default_model。

    CLI 的 /model 同时写这两处（cli/model_picker.py:244-248）；网页端必须同口径，
    否则 CLI 切了网页端不知道、网页端切了 CLI 不知道。
    """
    model = req.model.strip()
    if not model:
        raise HTTPException(400, "模型名不能为空")
    from core.engine.model_store import save_selection, load_selection

    provider = req.provider.strip()
    if not provider:
        from cli.model_picker import _infer_provider

        provider = _infer_provider(model) or ""
    save_selection(model, provider)

    # 同步项目内 app_config.json（CLI 读它作为 default_model）
    try:
        from cli.model_picker import APP_CONFIG_PATH

        cfg = _read_json(APP_CONFIG_PATH, {})
        cfg.setdefault("llm", {})["default_model"] = model
        APP_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = APP_CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(APP_CONFIG_PATH)
    except Exception as exc:  # noqa: BLE001
        logger.warning("app_config 同步失败（model_selection 已写）: %s", exc)

    chosen, prov = load_selection()
    return {"model": chosen, "provider": prov, "display": chosen or "default"}


# ── 用户画像 ──────────────────────────────────────────────────────────────

@router.get("/profiles")
def list_profiles():
    rows = []
    p = _root() / "profiles"
    if p.is_dir():
        for f in sorted(p.glob("*.json")):
            data = _read_json(f, {})
            rows.append({
                "user_id": data.get("user_id") or f.stem,
                "name": data.get("name"),
                "facts": len(data.get("facts") or []),
                "preferences": len(data.get("preferences") or []),
                "updated_at": data.get("updated_at"),
                "file": f.name,
            })
    return {"profiles": rows, "total": len(rows)}


@router.get("/profiles/{user_id}")
def get_profile(user_id: str):
    p = _root() / "profiles" / f"{user_id}.json"
    if not p.exists():
        raise HTTPException(404, "画像不存在")
    return _read_json(p, {})


class FactReq(BaseModel):
    content: str
    category: str = "fact"


@router.post("/profiles/{user_id}/facts")
def add_fact(user_id: str, req: FactReq):
    """写入画像 facts（与 CLI memory 同一文件）。"""
    content = req.content.strip()
    if not content:
        raise HTTPException(400, "内容不能为空")
    p = _root() / "profiles" / f"{user_id}.json"
    data = _read_json(p, {"user_id": user_id, "facts": [], "preferences": [], "created_at": time.time()})
    data.setdefault("facts", []).append({
        "content": content,
        "category": req.category,
        "fact_id": os.urandom(6).hex(),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return {"ok": True, "facts": len(data["facts"])}


# ── 通用数据域浏览 ────────────────────────────────────────────────────────

@router.get("/domain/{name}")
def list_domain(name: str, limit: int = 50):
    """浏览 ~/.xiaolei/<name> 目录下的文件（受控白名单，不读任意路径）。"""
    allowed = {"skills", "plugins", "plugins_disabled", "todos", "plans", "workflows",
               "workflow_runs", "goals", "notes", "memory", "sessions",
               "subagent_sessions", "ui_tool_steps", "projects"}
    if name not in allowed:
        raise HTTPException(400, f"不允许的数据域: {name}")
    p = _root() / name
    if not p.is_dir():
        return {"name": name, "items": [], "total": 0}
    items = []
    for f in sorted(p.iterdir(), key=lambda x: x.stat().st_mtime if x.is_file() else 0, reverse=True)[:limit]:
        items.append({
            "name": f.name,
            "is_dir": f.is_dir(),
            "size": f.stat().st_size if f.is_file() else 0,
            "mtime": f.stat().st_mtime,
        })
    return {"name": name, "items": items, "total": _dir_count(name)}


@router.get("/file/{name}/{filename}")
def read_file(name: str, filename: str, max_bytes: int = 20000):
    """读取 ~/.xiaolei/<name>/<filename> 文本（白名单域 + 防目录穿越 + 截断）。"""
    allowed = {"skills", "plugins", "todos", "plans", "workflows", "goals", "notes", "memory"}
    if name not in allowed or "/" in filename or ".." in filename:
        raise HTTPException(400, "非法路径")
    p = _root() / name / filename
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    try:
        raw = p.read_bytes()[:max_bytes]
        return {"name": filename, "content": raw.decode("utf-8", errors="replace"),
                "truncated": p.stat().st_size > max_bytes}
    except OSError as exc:
        raise HTTPException(400, f"读取失败: {exc}")


# ── 插件状态 ──────────────────────────────────────────────────────────────

@router.get("/plugin-state")
def plugin_state():
    return _read_json(_root() / "plugin_state.json", {})


# ── env 只回键名 ──────────────────────────────────────────────────────────

@router.get("/env-keys")
def env_keys():
    p = _root() / ".env"
    keys: List[str] = []
    if p.is_file():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                keys.append(line.split("=", 1)[0].strip())
    return {"keys": keys, "total": len(keys), "note": "仅键名，不返回密钥值"}
