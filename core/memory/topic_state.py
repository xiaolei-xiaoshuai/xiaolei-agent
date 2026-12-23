"""主题活状态层 — 对标 Claude Code memory/*.md ("状态"而非"日志")

设计目标 (2026-11-16): 在 Hermes 日期切片执行记录之上加一层"工作记忆"层:

  一条主题线 = 一个原地持续更新的 state.md (状态而非日志), 内含
  当前真值 / 根因 / 已改文件 / 验证结果 / 遗留项 / 坑(PITs) / 可复用资产,
  并带 frontmatter (name/description/type/originSessionId/modified/status/next_step),
  实现跨会话双向溯源 + 显式纠错。配套一份薄索引 MEMORY.md
  (一行 "主题 — 现状 + 下一步") 供快速检索。

与 conversation_ledger (JSONL 日志) 的分工:
  - ledger: append-only 事件流, 可查不可改 (取证/审计, 见 conversation_ledger.py)
  - topic_state: 原地更新的活状态, 可改可纠 (交接/行动, 见本文件)
  两者通过 originSessionId 双向链接: state.md 的 originSessionId 指回
  哪个会话蒸馏出了这条知识; ledger 按 session_id 可把该会话全部事件弄回来.

存储:
  data_path("memory")/topics/<slug>/state.md   (与 short_term_memory 同根, ~小雷片小龙虚/memory/)
  data_path("memory")/MEMORY.md                (薄索引)
"""

from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..paths import data_path

MEMORY_ROOT = data_path("memory")
TOPICS_DIR = MEMORY_ROOT / "topics"
INDEX_PATH = MEMORY_ROOT / "MEMORY.md"

# frontmatter 字段 (机器信封, 与 short_term_memory 的 --- 风格保持一致)
_FRONTMATTER_KEYS = (
    "name", "description", "type", "originSessionId", "modified",
    "status", "next_step",
)

# 正文分节标题 (顺序固定, 便于稳定解析与渲染)
_SECTION_HEADS: Tuple[str, ...] = (
    "## 当前真值",
    "## 根因",
    "## 已改文件",
    "## 验证结果",
    "## 遗留项",
    "## 坑 (PITs)",
    "## 可复用资产",
    "## 显式纠错",
)

_DEFAULT_STATUS = "active"


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_slug(name: str) -> str:
    """把主题名压成文件系统安全的 slug (小写, 连字符, 去特殊字符)."""
    slug = re.sub(r"[^\w一-鿿\-]+", "-", name.strip()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug.lower() or "untitled"


def _topic_dir(slug: str) -> Path:
    # 统一入口做 slug 净化: 传 "TUI/Spinner:x?" 也只会落一个安全目录,
    # 防 "/" 把路径嵌套出去、":" 在部分文件系统上翻车。
    return TOPICS_DIR / _safe_slug(slug)


def _state_path(slug: str) -> Path:
    return _topic_dir(slug) / "state.md"


def _parse_frontmatter(content: str) -> Tuple[Dict[str, str], str]:
    """解析 --- frontmatter, 返回 (meta, body). 无 frontmatter 时 meta 为空."""
    meta: Dict[str, str] = {}
    rest = content
    if content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            for line in parts[1].strip().split("\n"):
                if ":" in line:
                    k, _, v = line.partition(":")
                    meta[k.strip()] = v.strip()
            rest = parts[2]
    return meta, rest.lstrip("\n")


def _build_frontmatter(meta: Dict[str, str]) -> str:
    lines = ["---"]
    for k in _FRONTMATTER_KEYS:
        v = str(meta.get(k, "")).strip()
        if v:
            lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines)


def _split_sections(body: str) -> Dict[str, str]:
    """把正文按 ## 标题拆成 {标题: 内容}。缺失分节则空字符串。"""
    sections: Dict[str, str] = {h: "" for h in _SECTION_HEADS}
    # 找出每个标题出现的位置
    head_re = re.compile(r"^##\s+(.+)$", re.M)
    positions = [(m.group(1), m.start()) for m in head_re.finditer(body)]
    for idx, (title, start) in enumerate(positions):
        end = positions[idx + 1][1] if idx + 1 < len(positions) else len(body)
        content = body[start:end]
        # 去掉标题行本身
        first_nl = content.find("\n")
        if first_nl != -1:
            content = content[first_nl + 1:]
        # 键用完整标题 (与 _SECTION_HEADS / 初始化的键一致), 否则写进短标题
        # 键、完整键留空, round-trip 全丢 (2026-11-17 守卫实测抓到)。
        sections[f"## {title}"] = content.strip()
    return sections


def _render_state(meta: Dict[str, str], sections: Dict[str, str]) -> str:
    """把 meta + sections 渲染成完整的 state.md 文本。"""
    out = [_build_frontmatter(meta), ""]
    for head in _SECTION_HEADS:
        out.append(head)
        out.append(sections.get(head, "") or "")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _atomic_write(path: Path, text: str) -> None:
    """原子写入 (先写临时文件再 rename), 避免并发/崩溃留下半文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".state.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ── 公共 API ──────────────────────────────────────────────────────────────

def list_topics() -> List[Dict[str, Any]]:
    """列出所有主题 (按 modified 从新到旧)。每项含 frontmatter 字段 + slug。"""
    topics: List[Dict[str, Any]] = []
    if not TOPICS_DIR.exists():
        return topics
    for d in sorted(TOPICS_DIR.iterdir()):
        if not d.is_dir():
            continue
        sp = _state_path(d.name)
        if not sp.exists():
            continue
        try:
            text = sp.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, body = _parse_frontmatter(text)
        sections = _split_sections(body)
        first_val = sections.get("## 当前真值", "").strip().split("\n", 1)[0]
        topics.append({
            "slug": d.name,
            "name": meta.get("name", d.name),
            "description": meta.get("description", ""),
            "type": meta.get("type", ""),
            "originSessionId": meta.get("originSessionId", ""),
            "modified": meta.get("modified", ""),
            "status": meta.get("status", _DEFAULT_STATUS),
            "next_step": meta.get("next_step", ""),
            "current_value": first_val[:120],
        })
    topics.sort(key=lambda t: t.get("modified") or "", reverse=True)
    return topics


def get_topic(slug: str) -> Optional[Dict[str, Any]]:
    """读取一份主题活状态 (None 表示不存在)。"""
    sp = _state_path(slug)
    if not sp.exists():
        return None
    try:
        text = sp.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, body = _parse_frontmatter(text)
    sections = _split_sections(body)
    return {
        "slug": slug,
        **{k: meta.get(k, "") for k in _FRONTMATTER_KEYS},
        "sections": sections,
    }


def set_topic(
    slug: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    type_: Optional[str] = None,
    origin_session_id: Optional[str] = None,
    status: Optional[str] = None,
    next_step: Optional[str] = None,
    sections: Optional[Dict[str, str]] = None,
    merge: bool = True,
) -> Dict[str, Any]:
    """新建或更新一份主题活状态 (upsert, 原地更新).

    merge=True 时, 既有 frontmatter 字段与正文分节会被保留并只覆盖传入的字段;
    merge=False 时整份重写为传入字段。返回写入后的完整主题 dict。
    """
    sp = _state_path(slug)
    existing: Dict[str, Any] = {}
    if sp.exists() and merge:
        try:
            meta, body = _parse_frontmatter(sp.read_text(encoding="utf-8"))
            existing = {"meta": dict(meta), "sections": _split_sections(body)}
        except OSError:
            existing = {}

    meta = existing.get("meta", {}) if merge else {}
    cur_sections = existing.get("sections", {}) if merge else {h: "" for h in _SECTION_HEADS}

    # 归一 frontmatter
    if name is not None:
        meta["name"] = name
    if description is not None:
        meta["description"] = description
    if type_ is not None:
        meta["type"] = type_
    if origin_session_id is not None:
        meta["originSessionId"] = origin_session_id
    if status is not None:
        meta["status"] = status
    if next_step is not None:
        meta["next_step"] = next_step
    meta["modified"] = _now_iso()
    # slug 与 name 首次建立时同步
    if not meta.get("name"):
        meta["name"] = name or slug

    # 归一正文分节
    if sections:
        for head, text in sections.items():
            cur_sections[head] = text

    text = _render_state(meta, cur_sections)
    _atomic_write(sp, text)

    return {
        "slug": _safe_slug(slug),
        **{k: meta.get(k, "") for k in _FRONTMATTER_KEYS},
        "sections": cur_sections,
    }


def append_pit(slug: str, pit: str) -> Optional[Dict[str, Any]]:
    """向"坑 (PITs)"分节追加一条 (带时间戳)。返回更新后的主题, 不存在则 None."""
    topic = get_topic(slug)
    if topic is None:
        return None
    pits = topic["sections"].get("## 坑 (PITs)", "")
    entry = f"- [{_now_iso()}] {pit.strip()}"
    new_pits = (pits + "\n" + entry).strip() if pits else entry
    return set_topic(slug, sections={"## 坑 (PITs)": new_pits}, merge=True)


def correct(
    slug: str,
    old_judgment: str,
    new_judgment: str,
    reason: str,
) -> Optional[Dict[str, Any]]:
    """显式纠错: 在"显式纠错"分节记录"原判定 wrong -> 修正 right (原因)"。

    用于旧结论被推翻时原地更正, 并注明原因, 不让下游被毒化
    (对标 Claude Code 的自我纠错原语)。
    """
    topic = get_topic(slug)
    if topic is None:
        return None
    corr = topic["sections"].get("## 显式纠错", "")
    entry = (
        f"- [{_now_iso()}] 原判定: {old_judgment.strip()}\n"
        f"  修正为: {new_judgment.strip()}\n"
        f"  原因: {reason.strip()}"
    )
    new_corr = (corr + "\n" + entry).strip() if corr else entry
    return set_topic(slug, sections={"## 显式纠错": new_corr}, merge=True)


def refresh_index() -> str:
    """(重)生成薄索引 MEMORY.md: 一行 "主题 — 现状 + 下一步"。

    索引只管检索指针, 所有细节在 state.md 叶子里。返回索引文本。
    """
    topics = list_topics()
    lines = [
        "# 主题活状态索引",
        "",
        "每条主题对应一个原地更新的 `topics/<slug>/state.md` (状态而非日志);",
        "索引只放指针与一句话现状+下一步, 细节见叶子文件。",
        "",
        "| 主题 | 状态 | 现状 + 下一步 | 来源会话 |",
        "|---|---|---|---|",
    ]
    for t in topics:
        status = t.get("status") or _DEFAULT_STATUS
        progress = (t.get("current_value") or "")[:60]
        nxt = (t.get("next_step") or "—")[:40]
        origin = t.get("originSessionId") or "—"
        name = t.get("name") or t["slug"]
        label = f"{name} (`{t['slug']}`)" if name != t["slug"] else f"`{t['slug']}`"
        lines.append(
            f"| {label} | {status} | {progress} · 下一步: {nxt} | {origin} |"
        )
    lines.append("")
    lines.append(
        "分节: 当前真值 / 根因 / 已改文件 / 验证结果 / 遗留项 / 坑(PITs) / 可复用资产 / 显式纠错"
    )
    text = "\n".join(lines) + "\n"
    _atomic_write(INDEX_PATH, text)
    return text
