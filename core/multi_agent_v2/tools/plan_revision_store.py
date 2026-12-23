"""计划修订归档（P2-B，2026-12-05）。

B级修订（计划删项 / 推翻已 done 项）在覆盖前，把 `ctx.plan` 与
`ctx.active_todos` 的旧状态原子快照写
`<state_dir>/plans/<sid>.v<gen>.json`，供跨轮续接回滚/参考。

单一来源，与 `todo_store` 对齐：
- `_plans_dir()` → `<state_dir>/plans/`（lazy 走 `core.paths.state_dir()`，测试经
  `XIAOLEI_STATE_DIR` hermetic 重定向）
- 所有写 best-effort，绝不抛；写失败只 log
- sid 安全校验 `^[\\w\\-]{1,64}$`，防路径穿越
- 平铺形态，gen 唯一，**不覆盖旧版**（同 sid 不同 gen 各一文件）
"""

import json
import logging
import os
import re
import tempfile
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_SID_SAFE_RE = re.compile(r"^[\w\-]{1,64}$")


def _plans_dir() -> str:
    """计划归档目录（lazy 解析，对齐 todo_store 的 state_dir() 形态）。"""
    from core.paths import state_dir

    d = os.path.join(str(state_dir()), "plans")
    os.makedirs(d, exist_ok=True)
    return d


def _plan_path(sid: str, generation: int) -> str:
    return os.path.join(_plans_dir(), f"{sid}.v{generation}.json")


def _atomic_write(path: str, data: Dict[str, Any]) -> bool:
    """原子写（tmp + rename），失败只 log 不抛。"""
    try:
        directory = os.path.dirname(path)
        fd, tmp = tempfile.mkstemp(prefix=f".plan_v", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return True
    except Exception as e:  # noqa: BLE001 — 归档失败不阻断主流程
        logger.warning("plan_revision_store 归档失败 %s: %s", path, e)
        return False


def archive_plan_revision(
    sid: str,
    generation: int,
    plan_steps: List[Any],
    active_todos: List[Any],
    reason: str,
) -> Optional[str]:
    """把本轮修订前的旧计划状态归档为 `<sid>.v<gen>.json`。

    gen 唯一，不覆盖已存在的旧版。返回写入路径，失败返回 None。
    """
    sid = str(sid or "")
    if not _SID_SAFE_RE.match(sid):
        logger.warning("archive_plan_revision: 非法 sid 跳过: %r", sid[:80])
        return None
    try:
        # 序列化 plan 步骤：兼容 dataclass / dict / 兼容对象
        def _step_to_dict(s: Any) -> Dict[str, Any]:
            if isinstance(s, dict):
                return {str(k): v for k, v in s.items()}
            if hasattr(s, "__dataclass_fields__"):
                out: Dict[str, Any] = {}
                for f in s.__dataclass_fields__.keys():
                    out[f] = getattr(s, f)
                return out
            if hasattr(s, "__dict__"):
                return {str(k): v for k, v in vars(s).items() if not k.startswith("_")}
            return {"content": str(s), "status": str(getattr(s, "status", ""))}

        data = {
            "sid": sid,
            "generation": int(generation),
            "archived_at": datetime.now().isoformat(timespec="seconds"),
            "reason": reason,
            "plan_steps": [_step_to_dict(s) for s in (plan_steps or [])],
            "active_todos": [
                t if isinstance(t, dict) else {"content": str(t), "status": ""}
                for t in (active_todos or [])
            ],
        }
        path = _plan_path(sid, int(generation))
        # 不覆盖旧版：若该 gen 文件已存在，直接返回既有路径（幂等）
        if os.path.exists(path):
            return path
        if _atomic_write(path, data):
            return path
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("archive_plan_revision 序列化失败 sid=%s gen=%s: %s", sid, generation, e)
        return None


def load_plan_revision(sid: str, generation: int) -> Optional[Dict[str, Any]]:
    """读回指定版本快照。无文件/坏文件 → None，绝不抛。"""
    sid = str(sid or "")
    if not _SID_SAFE_RE.match(sid):
        return None
    try:
        path = _plan_path(sid, int(generation))
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001 — 坏文件降级为 None，不阻断
        logger.warning("load_plan_revision 读取失败 sid=%s gen=%s: %s", sid, generation, e)
        return None


def list_plan_revisions(sid: str) -> List[Tuple[int, str]]:
    """按 gen 升序列出版本：[(generation, path), ...]。"""
    sid = str(sid or "")
    if not _SID_SAFE_RE.match(sid):
        return []
    try:
        d = _plans_dir()
    except Exception:
        return []
    out: List[Tuple[int, str]] = []
    prefix = f"{sid}.v"
    suffix = ".json"
    try:
        for name in os.listdir(d):
            if not (name.startswith(prefix) and name.endswith(suffix)):
                continue
            middle = name[len(prefix) : -len(suffix)]
            try:
                gen = int(middle)
            except ValueError:
                continue
            out.append((gen, os.path.join(d, name)))
    except OSError:
        return []
    out.sort(key=lambda pair: pair[0])
    return out


def latest_generation(sid: str) -> int:
    """现有最大 gen（无归档 → 0），供跨轮恢复 plan_generation。"""
    try:
        revs = list_plan_revisions(sid)
    except Exception:
        return 0
    if not revs:
        return 0
    return revs[-1][0]
