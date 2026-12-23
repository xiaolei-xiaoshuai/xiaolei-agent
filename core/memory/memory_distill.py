"""Memory Distiller — 把 MEMORY.md 从"文件清单"升级为"高信号认知条目"

修复 V2 诊断 P0② (MEMORY.md 质量): 当前 _update_index 写 ~1183 行文件清单,
低信号、占满 token。这里策展 user_profile 的 facts/preferences (已 consolidate
封顶) + 少量最近文件, 渲染成 ~2.8KB 紧凑认知块; LLM 可用时加一段精炼"认知画像",
不可用时纯确定性策展 (永不阻塞 STM 热路径)。

安全前提: MEMORY.md 无人回解析 (仅 list_memories 查存在性), 故改格式无副作用。
对外入口:
  - `build_memory_md(user_id)` (确定性, 供 _update_index 热路径调用)
  - `distill_memory_narrative(user_id)` (async, 供 LLM 可用处调用)
"""

import logging
from typing import List, Optional

logger = logging.getLogger(__name__)

_MAX_BYTES = 2800  # 目标 ~2.8KB


def _curate(user_id: str) -> dict:
    """确定性策展: 取 user_profile 高信号 facts/preferences, 去重封顶。"""
    prefs: List[str] = []
    facts: List[str] = []
    try:
        from core.memory.user_profile import get_user_profile
        prof = get_user_profile(user_id)
        for p in prof.preferences[:12]:
            c = str(p.get("content", "")).strip()
            if c and c not in prefs:
                prefs.append(c)
        for f in prof.facts[:20]:
            c = str(f.get("content", "")).strip()
            if c and c not in facts:
                facts.append(c)
    except Exception:
        pass
    return {"preferences": prefs[:12], "facts": facts[:20]}


def _recent_files(user_id: str, n: int = 8) -> List[str]:
    try:
        from core.memory.short_term_memory import _user_dir
        udir = _user_dir(user_id)
        files = [f for f in udir.glob("*.md")
                 if f.name not in ("MEMORY.md", "meta_summary.md")]
        files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        return [f.name for f in files[:n]]
    except Exception:
        return []


def build_memory_md(user_id: str, narrative: Optional[str] = None) -> str:
    """渲染紧凑 MEMORY.md (确定性策展 + 可选 LLM 叙述), 封顶 ~2.8KB。"""
    curated = _curate(user_id)
    prefs, facts = curated["preferences"], curated["facts"]
    recent = _recent_files(user_id)

    parts = [f"# MEMORY — {user_id}"]
    if narrative:
        parts += ["", "## 认知画像", str(narrative).strip()]
    if prefs:
        parts += ["## 用户偏好"] + [f"- {p[:120]}" for p in prefs]
    if facts:
        parts += ["## 高频事实"] + [f"- {f[:120]}" for f in facts]
    if recent:
        parts += ["## 最近记忆文件"] + [f"- {r}" for r in recent]
    if not (narrative or prefs or facts or recent):
        parts += ["", "_(暂无高信号认知条目)_"]

    text = "\n".join(parts)
    if len(text.encode("utf-8")) > _MAX_BYTES:
        text = _trim_budget(text, _MAX_BYTES)
    return text


def _trim_budget(text: str, budget: int) -> str:
    """超预算时按行保留, 尾注截断条数 (优先保住前面的高信号节)。"""
    lines = text.split("\n")
    kept, size = [], 0
    for ln in lines:
        cost = len(ln.encode("utf-8")) + 1
        if size + cost > budget:
            kept.append(f"_(其余 {len(lines) - len(kept)} 行已截断)_")
            break
        kept.append(ln)
        size += cost
    return "\n".join(kept)


def refresh_memory_md(user_id: str, narrative: Optional[str] = None) -> str:
    """build + 写盘 (确定性, 供 _update_index 热路径)。失败抛异常由调用方兜底。"""
    from core.memory.short_term_memory import _index_path
    text = build_memory_md(user_id, narrative=narrative)
    _index_path(user_id).write_text(text, encoding="utf-8")
    return text


async def distill_memory_narrative(user_id: str) -> Optional[str]:
    """尽力用 LLM 把 facts/preferences 提炼成 3-4 句"认知画像"; 失败/无料返回 None。"""
    try:
        curated = _curate(user_id)
        if not (curated["preferences"] or curated["facts"]):
            return None  # 无认知料, 不硬造
        from ..engine.llm_backend import get_llm_router
        router = get_llm_router()
        if not router:
            return None
        material = []
        if curated["preferences"]:
            material.append("偏好: " + "; ".join(curated["preferences"][:8]))
        if curated["facts"]:
            material.append("事实: " + "; ".join(curated["facts"][:10]))
        prompt = "用户认知条目:\n" + "\n".join(material)
        result = await router.simple_chat(
            user_message=prompt,
            system_prompt="把上面的用户偏好/事实提炼成 3-4 句简洁的『用户认知画像』。"
                         "只输出画像本身, 不要标题或列表。",
            temperature=0.2,
            max_tokens=200,
        )
        narrative = (result or "").strip()
        if not narrative or "[LLM_MOCK]" in narrative:
            return None  # mock/占位 当不可用 (对标 plan_manager 约定)
        return narrative
    except Exception as e:
        logger.debug(f"MEMORY 认知画像 LLM 提炼不可用: {e}")
        return None
