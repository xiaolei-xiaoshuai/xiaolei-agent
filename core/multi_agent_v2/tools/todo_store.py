"""Todo 清单持久化与计数口径单一来源（P1 2026-12-05，交接报告「Todo 进度失准」）。

背景（根因 §2.4/§2.5 进度两套数据源）：
- write_todos 回执只数 status=="completed"，TUI 底栏数 completed/done → 2/6 vs 3/6
- _ACTIVE_TODOS_BY_SID 是进程内 dict：进程重启即丢；续轮 ctx.active_todos 不恢复
  → 底栏读到冻结陈旧进度（「陈旧 3/5」现场）

本模块是 todo 清单的单一数据面：
- normalize_todos / todo_is_done / count_progress：口径只此一份，回执与 TUI 共用
- persist_todos / load_persisted_todos：落 <state_dir>/todos/<sid>.json，
  跨会话/跨进程可恢复（对齐 goal_store 按 task 隔离的持久化形态）

红线（AGENTS.md）：
- core 不 import cli；读路径（cli.tui_chrome）只调这里，渲染层不碰盘
- 持久化 best-effort：任何异常吞掉（写清单不能把主执行路径搞崩）
- 测试 hermetic：目录走 core.paths.state_dir()（测试环境经 _hermetic_environment
  重定向），绝不在收集期固化真实家目录
"""
import json
import logging
import os
import re
import tempfile
from datetime import datetime
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# sid 只允许安全字符（会话 id 是 hex/短串），防路径穿越
_SID_SAFE_RE = re.compile(r"^[\w\-]{1,64}$")


def _todos_dir() -> str:
    """todo 持久化目录（lazy 解析，对齐 goal_store 的 state_dir() 形态）。"""
    from core.paths import state_dir

    d = os.path.join(str(state_dir()), "todos")
    os.makedirs(d, exist_ok=True)
    return d


def normalize_todos(raw) -> List[dict]:
    """归一化 todo 列表 → [{"content","status"}]，顺序不变。

    入口容忍三种形态（真实 ctx.active_todos 被手工/测试塞过）：
    dict（标准）/ 二元组 (content, status) / 裸字符串（= pending）。
    dict 形态保留 §4.5 血缘键 origin（discovered=执行中新增, TUI 标注用），
    以及 reason（打叉原因，2026-12-05：failed 项必须讲清为什么）。
    """
    out: List[dict] = []
    if not isinstance(raw, (list, tuple)):
        return out
    for t in raw:
        if isinstance(t, dict):
            item = {
                "content": str(t.get("content") or "").strip(),
                "status": str(t.get("status") or "pending").strip() or "pending",
            }
            if str(t.get("origin") or "") in ("discovered", "planned"):
                item["origin"] = str(t["origin"])
            _reason = str(t.get("reason") or "").strip()
            if _reason:
                item["reason"] = _reason
            out.append(item)
        elif isinstance(t, (list, tuple)) and len(t) >= 2:
            out.append(
                {
                    "content": str(t[0] or "").strip(),
                    "status": str(t[1] or "pending").strip() or "pending",
                }
            )
        else:
            out.append({"content": str(t or "").strip(), "status": "pending"})
    return out


def todo_is_done(status) -> bool:
    """完成口径单一来源：completed / done 算完成，其余（pending/in_progress/failed）不算。"""
    return str(status or "").strip().lower() in ("completed", "done")


def count_progress(todos) -> Tuple[int, int]:
    """(done, total) — 回执与 TUI 底栏必须都用这个，口径才一致。"""
    norm = normalize_todos(todos)
    done = sum(1 for t in norm if todo_is_done(t.get("status")))
    return done, len(norm)


def persist_todos(sid: str, todos) -> bool:
    """把清单原子落盘 <state_dir>/todos/<sid>.json。best-effort，失败只 log 不抛。"""
    sid = str(sid or "")
    if not _SID_SAFE_RE.match(sid):
        logger.warning("persist_todos: 非法 sid 跳过: %r", sid[:80])
        return False
    data = {
        "todos": normalize_todos(todos),
        "saved_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        path = os.path.join(_todos_dir(), f"{sid}.json")
        # 原子写: tmp + rename（同 goal_store 防半写文件口径）
        fd, tmp = tempfile.mkstemp(prefix=f".{sid}.", suffix=".tmp", dir=os.path.dirname(path))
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
    except Exception as e:  # noqa: BLE001 — 持久化失败不阻断主流程
        logger.warning("persist_todos 落盘失败 sid=%s: %s", sid, e)
        return False


def load_persisted_todos(sid: str) -> List[dict]:
    """读回持久化清单（跨进程恢复用）。无文件/坏文件 → []，绝不抛。"""
    sid = str(sid or "")
    if not _SID_SAFE_RE.match(sid):
        return []
    try:
        path = os.path.join(_todos_dir(), f"{sid}.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return normalize_todos(data.get("todos"))
    except FileNotFoundError:
        return []
    except Exception as e:  # noqa: BLE001 — 坏文件降级为空清单，不阻断
        logger.warning("load_persisted_todos 读取失败 sid=%s: %s", sid, e)
        return []
