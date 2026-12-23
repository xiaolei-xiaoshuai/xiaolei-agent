"""项目级长期记忆 — 对标 CodeBuddy ~/.codebuddy/projects/ 的文件式记忆。

每个项目一份目录，含四类分类文件 + 一份薄索引::

    ~/.xiaolei/projects/<project_id>/
        ├── MEMORY.md        索引（按四类分组，一行一条 + 一句话摘要）
        ├── user.md          用户画像 / 偏好 / 跨项目习惯
        ├── feedback.md      用户对做法的纠正与确认（含 Reason / Scope）
        ├── project.md       项目背景 / 架构 / 决策 / 目标 / 截止日期
        ├── reference.md     外部信息位置（文档 / 看板 / 群聊 / 系统）
        └── .project.json    元数据（cwd / project_id / 时间戳）

项目内镜像（单向，只读，可进 git）::

    <cwd>/.xiaolei/memory/{MEMORY.md,user.md,feedback.md,project.md,reference.md}

设计约束：
  · 路径**懒解析**（simulate workspace.py）——绝不在 import 期固化 Path，测试靠
    XIAOLEI_STATE_DIR / XIAOLEI_PROJECTS_ROOT 隔离，不会被收集期提前固化。
  · 复用 core.memory.topic_state 的纯函数（frontmatter / 原子写），但不碰它的
    模块级 MEMORY_ROOT（那是 import 期固化的反模式）。
  · 写入主源成功后才做镜像；镜像失败只警告，不影响主流程。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from ..paths import safe_cwd, state_dir
from .topic_state import (
    _atomic_write,
    _parse_frontmatter,
    _safe_slug,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CATEGORIES",
    "project_id_for",
    "projects_root",
    "set_projects_root",
    "reset_projects_root",
    "bind_project",
    "current_project",
    "list_memories",
    "read_memory",
    "save_memory",
    "remove_memory",
    "refresh_index",
    "get_project_context",
    "last_modified",
    "sync_mirror",
]

CATEGORIES = ("user", "feedback", "project", "reference")
_CATEGORY_DESC = {
    "user": "用户画像 / 偏好 / 跨项目习惯",
    "feedback": "用户对做法的纠正与确认（含 Reason / Scope）",
    "project": "项目背景 / 架构 / 决策 / 目标 / 截止日期",
    "reference": "外部信息位置（文档 / 看板 / 群聊 / 系统）",
}
_INDEX_NAME = "MEMORY.md"
_META_NAME = ".project.json"
_README_NAME = "_README.md"
_INDEX_MAX_LINES = 150

# ── 路径哨兵（懒解析，仿 workspace.py:89-113）────────────────────────────
_PROJECTS_ROOT_OVERRIDE: Optional[str] = None
_BOUND_PROJECT: ContextVar[str] = ContextVar("xlb_agent_project", default="")


def set_projects_root(path: Optional[str]) -> None:
    """覆盖项目记忆根目录（传 None 恢复默认）。测试与嵌入方使用。"""
    global _PROJECTS_ROOT_OVERRIDE
    _PROJECTS_ROOT_OVERRIDE = str(path) if path else None


def reset_projects_root() -> None:
    global _PROJECTS_ROOT_OVERRIDE
    _PROJECTS_ROOT_OVERRIDE = None


def projects_root() -> Path:
    """根目录：setter > env XIAOLEI_PROJECTS_ROOT > state_dir()/projects。

    每次调用解析，不在 import 期固化（conftest 的 XIAOLEI_STATE_DIR 才能生效）。
    """
    raw = _PROJECTS_ROOT_OVERRIDE or os.environ.get("XIAOLEI_PROJECTS_ROOT")
    if raw:
        return Path(os.path.expanduser(raw)).expanduser()
    return state_dir() / "projects"


@contextmanager
def bind_project(project_id: str) -> Iterator[str]:
    """在当前上下文显式绑定项目（测试 / 工具内部调用）。"""
    token = _BOUND_PROJECT.set(project_id)
    try:
        yield project_id
    finally:
        _BOUND_PROJECT.reset(token)


def current_project() -> str:
    return _BOUND_PROJECT.get()


def project_id_for(cwd: Optional[str] = None) -> str:
    """cwd → 项目标识：中文 basename slug + 全路径 md5[:8] 防碰撞。"""
    raw = os.path.realpath(cwd or safe_cwd())
    base = os.path.basename(raw.rstrip(os.sep)) or "proj"
    slug = _safe_slug(base) or "proj"
    return f"{slug}-{hashlib.md5(raw.encode('utf-8')).hexdigest()[:8]}"


def _project_root(project_id: Optional[str] = None) -> Path:
    return projects_root() / (project_id or current_project() or project_id_for())


def _mirror_read_on() -> bool:
    """主源缺失时是否回退读项目内镜像（2026-12-20）。0/off/false/no 关闭。"""
    raw = os.environ.get("XIAOLEI_PROJECT_MEMORY_MIRROR_READ", "1")
    return raw.strip().lower() not in ("0", "off", "false", "no")


def _mirror_root(project_id: Optional[str] = None) -> Path:
    """<cwd>/.xiaolei/memory/ —— sync_mirror 写出的项目内镜像。"""
    pid = project_id or current_project() or project_id_for()
    cwd = _read_meta(_project_root(pid)).get("cwd") or safe_cwd()
    return Path(cwd) / ".xiaolei" / "memory"


def _file_names() -> List[str]:
    return [f"{c}.md" for c in CATEGORIES] + [_INDEX_NAME]


# ── 记录级解析（## <title> 即一条记忆）────────────────────────────────────
def _split_records(body: str) -> Dict[str, str]:
    records: Dict[str, str] = {}
    head_re = re.compile(r"^##\s+(.+?)\s*$", re.M)
    positions = [(m.group(1).strip(), m.start()) for m in head_re.finditer(body)]
    for i, (title, start) in enumerate(positions):
        end = positions[i + 1][1] if i + 1 < len(positions) else len(body)
        seg = body[start:end]
        nl = seg.find("\n")
        content = seg[nl + 1:] if nl != -1 else ""
        records[title] = content.strip()
    return records


def _build_fm(meta: Dict[str, str]) -> str:
    """渲染 frontmatter（输出全部非空字段，含 summaries，不能复用 topic_state 的白名单版）。"""
    lines = ["---"]
    for k, v in meta.items():
        v = str(v).strip()
        if v:
            lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines)


def _render_file(meta: Dict[str, str], records: Dict[str, str]) -> str:
    out = [_build_fm(meta), ""]
    for title, content in records.items():
        out.append(f"## {title}")
        out.append(content)
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _read_records(path: Path) -> tuple[Dict[str, str], Dict[str, str]]:
    if not path.exists():
        return {}, {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}, {}
    meta, body = _parse_frontmatter(text)
    return meta, _split_records(body)


def _summaries(meta: Dict[str, str]) -> Dict[str, str]:
    raw = meta.get("summaries", "")
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def _set_summaries(meta: Dict[str, str], summaries: Dict[str, str]) -> None:
    meta["summaries"] = json.dumps(summaries, ensure_ascii=False, sort_keys=True)


def _first_line(content: str) -> str:
    for line in content.splitlines():
        line = line.strip().lstrip("#>-").strip()
        if line:
            return line
    return ""


def _write_meta(root: Path, project_id: str, cwd: str) -> None:
    path = root / _META_NAME
    data: Dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    now = datetime.now().isoformat(timespec="seconds")
    data.update({
        "project_id": project_id,
        "cwd": os.path.realpath(cwd),
        "created_at": data.get("created_at") or now,
        "updated_at": now,
    })
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _read_meta(root: Path) -> Dict[str, Any]:
    path = root / _META_NAME
    if not path.exists():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


# ── 公共 API ────────────────────────────────────────────────────────────────
def save_memory(
    category: str,
    title: str,
    content: str,
    *,
    summary: Optional[str] = None,
    source_session_id: Optional[str] = None,
    project_id: Optional[str] = None,
    merge: bool = True,
) -> Dict[str, Any]:
    """新建或更新一条项目记忆（按 category + title 定位）。

    merge=True 保留同文件其它记录；False 整文件只留这一条。
    """
    if category not in CATEGORIES:
        raise ValueError(f"category 必须是 {CATEGORIES} 之一，收到 {category!r}")
    title = title.strip()
    if not title:
        raise ValueError("title 不能为空")

    pid = project_id or current_project() or project_id_for()
    root = _project_root(pid)
    path = root / f"{category}.md"

    meta, records = _read_records(path)
    if not merge:
        records = {}
    records[title] = content.strip()
    summaries = _summaries(meta)
    summaries[title] = (summary or _first_line(content))[:120]

    meta.update({
        "name": f"项目记忆 - {category}",
        "description": _CATEGORY_DESC[category],
        "type": category,
        "modified": datetime.now().isoformat(timespec="seconds"),
        "sourceSessionId": source_session_id or meta.get("sourceSessionId", ""),
    })
    _set_summaries(meta, summaries)

    _atomic_write(path, _render_file(meta, records))
    _write_meta(root, pid, _read_meta(root).get("cwd") or safe_cwd())
    index = refresh_index(pid)
    _sync_mirror_safe(root, pid)
    return {
        "category": category,
        "title": title,
        "path": str(path),
        "index": index,
    }


def remove_memory(category: str, title: str, project_id: Optional[str] = None) -> bool:
    """删除一条记忆；返回是否真的删掉了。"""
    if category not in CATEGORIES:
        return False
    pid = project_id or current_project() or project_id_for()
    root = _project_root(pid)
    path = root / f"{category}.md"
    meta, records = _read_records(path)
    if title not in records:
        return False
    del records[title]
    summaries = _summaries(meta)
    summaries.pop(title, None)
    _set_summaries(meta, summaries)
    meta["modified"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write(path, _render_file(meta, records))
    refresh_index(pid)
    _sync_mirror_safe(root, pid)
    return True


def read_memory(category: str, project_id: Optional[str] = None) -> str:
    """返回某类文件的完整文本（不存在返回空串）。

    主源缺失时回退读项目内镜像 — 把项目目录拷到新机器也能拿到记忆。
    """
    if category not in CATEGORIES:
        return ""
    path = _project_root(project_id) / f"{category}.md"
    if not path.exists() and _mirror_read_on():
        path = _mirror_root(project_id) / f"{category}.md"
    try:
        return path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        return ""


def list_memories(project_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """列出全部记忆（含 category / title / summary / content）。"""
    root = _project_root(project_id)
    out: List[Dict[str, Any]] = []
    for cat in CATEGORIES:
        meta, records = _read_records(root / f"{cat}.md")
        summaries = _summaries(meta)
        for title, content in records.items():
            out.append({
                "category": cat,
                "title": title,
                "summary": summaries.get(title) or _first_line(content),
                "content": content,
            })
    return out


def refresh_index(project_id: Optional[str] = None) -> str:
    """(重)生成 MEMORY.md 薄索引，≤ _INDEX_MAX_LINES 行。返回索引文本。"""
    root = _project_root(project_id)
    pid = project_id or current_project() or project_id_for()
    lines = [
        "# 项目记忆索引",
        "",
        f"项目标识: `{pid}`。本索引只放摘要与指针，细节见四类分类文件。",
        "",
    ]
    total = 0
    for cat in CATEGORIES:
        meta, records = _read_records(root / f"{cat}.md")
        if not records:
            continue
        summaries = _summaries(meta)
        lines.append(f"## {cat}")
        for title, content in records.items():
            summary = summaries.get(title) or _first_line(content)
            anchor = re.sub(r"[^\w一-鿿]+", "-", title).strip("-").lower()
            lines.append(f"- [{title}]({cat}.md#{anchor}) — {summary[:100]}")
            total += 1
        lines.append("")
        if total + len(lines) >= _INDEX_MAX_LINES:
            break
    if total == 0:
        lines.append("（暂无记忆。用 project_memory_save 写入。）")
        lines.append("")
    text = "\n".join(lines).rstrip() + "\n"
    _atomic_write(root / _INDEX_NAME, text)
    return text


def get_project_context(project_id: Optional[str] = None, max_chars: int = 4000) -> str:
    """注入用：索引全文 + 四类摘要列表，截断到 max_chars。

    主源索引缺失时回退读项目内镜像（记忆跟着项目走）。
    """
    root = _project_root(project_id)
    index_path = root / _INDEX_NAME
    if not index_path.exists() and _mirror_read_on():
        mirror = _mirror_root(project_id)
        if (mirror / _INDEX_NAME).exists():
            root = mirror
            index_path = root / _INDEX_NAME
    if not index_path.exists():
        return ""
    try:
        idx = index_path.read_text(encoding="utf-8").rstrip()
    except OSError:
        return ""
    lines = [idx, "", "── 分类摘要 ──"]
    for cat in CATEGORIES:
        meta, records = _read_records(root / f"{cat}.md")
        if not records:
            continue
        summaries = _summaries(meta)
        lines.append(f"[{cat}]")
        for title, content in records.items():
            summary = summaries.get(title) or _first_line(content)
            lines.append(f"  - {title}: {summary[:100]}")
    text = "\n".join(lines).rstrip()
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…(项目记忆已截断)"
    return text


def last_modified(project_id: Optional[str] = None) -> float:
    """五份文件的最大 mtime，供 coordinator 做缓存失效（含项目镜像回退）。"""
    roots = [_project_root(project_id)]
    if _mirror_read_on():
        roots.append(_mirror_root(project_id))
    latest = 0.0
    for root in roots:
        for name in _file_names():
            p = root / name
            try:
                if p.exists():
                    latest = max(latest, p.stat().st_mtime)
            except OSError:
                pass
    return latest


def sync_mirror(project_id: Optional[str] = None) -> bool:
    """把主目录五份文件单向镜像到 <cwd>/.xiaolei/memory/。"""
    if os.environ.get("XIAOLEI_PROJECT_MEMORY_MIRROR", "1") == "0":
        return False
    pid = project_id or current_project() or project_id_for()
    root = _project_root(pid)
    cwd = _read_meta(root).get("cwd") or safe_cwd()
    mirror = Path(cwd) / ".xiaolei" / "memory"
    mirror.mkdir(parents=True, exist_ok=True)
    for name in _file_names():
        src = root / name
        if src.exists():
            _atomic_write(mirror / name, src.read_text(encoding="utf-8"))
    _atomic_write(
        mirror / _README_NAME,
        "# 项目记忆镜像（自动生成）\n\n"
        "本目录由小雷 agent 从 ~/.xiaolei/projects/ 单向同步，请勿手工编辑。\n",
    )
    return True


def _sync_mirror_safe(root: Path, project_id: str) -> None:
    """镜像失败只警告——主写入已成功，绝不让同步拖垮主流程。"""
    try:
        sync_mirror(project_id)
    except Exception as e:  # noqa: BLE001 - 镜像是 best-effort
        logger.warning("项目记忆镜像同步失败 (%s): %s", root, e)


# ── CLI: python -m core.memory.project_memory ──────────────────────────────
def _main() -> None:  # pragma: no cover - CLI 手动验证
    import argparse

    ap = argparse.ArgumentParser(description="项目级长期记忆管理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化当前项目记忆目录并生成空索引")
    sub.add_parser("list", help="列出所有记忆")
    show = sub.add_parser("show", help="查看某类记忆原文")
    show.add_argument("category", choices=CATEGORIES)
    save = sub.add_parser("save", help="写入一条记忆")
    save.add_argument("category", choices=CATEGORIES)
    save.add_argument("title")
    save.add_argument("content")
    save.add_argument("--summary", default=None)
    save.add_argument("--session", default=None)
    rm = sub.add_parser("remove", help="删除一条记忆")
    rm.add_argument("category", choices=CATEGORIES)
    rm.add_argument("title")
    sub.add_parser("index", help="重建索引")
    sub.add_parser("sync", help="手动同步项目内镜像")

    args = ap.parse_args()
    if args.cmd == "init":
        refresh_index()
        print(f"已初始化: {_project_root()}")
    elif args.cmd == "list":
        for m in list_memories():
            print(f"[{m['category']}] {m['title']} — {m['summary']}")
    elif args.cmd == "show":
        print(read_memory(args.category))
    elif args.cmd == "save":
        save_memory(
            args.category, args.title, args.content,
            summary=args.summary, source_session_id=args.session,
        )
        print(f"已保存 [{args.category}] {args.title}")
    elif args.cmd == "remove":
        print("已删除" if remove_memory(args.category, args.title) else "未找到")
    elif args.cmd == "index":
        print(refresh_index())
    elif args.cmd == "sync":
        print("已同步" if sync_mirror() else "镜像已禁用或同步失败")


if __name__ == "__main__":  # pragma: no cover
    _main()
