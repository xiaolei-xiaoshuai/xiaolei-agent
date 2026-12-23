"""Skill loader — discover and load SKILL.md files

ponytail: replicates OpenCode's skill system — scan known dirs, parse frontmatter,
return content on demand. Used by the `skill` tool and system prompt injection.

2026-12-02 T4 (OpenMausBot per-bot SKILL.md 库对标): 在 state skills 根下加 per-bot
子目录 `~/.xiaolei/skills/<bot_id>/SKILL.md`，会话绑到某 bot 时系统提示里多注入一节
该 bot 的专属技能（bot skills 同名时优先级高于 base，覆盖）。bot scope 走 ContextVar，
缺省 / 未 set 时行为与改动前完全一致（不过滤、不报缺目录）。
"""

import os
import re
import logging
import xml.sax.saxutils as xml_escape
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# 当前会话绑定的 bot_id（缺省空串 = 不按 bot 过滤，全量 skills）。
# 由 chat_handler / session 构造器在拿到会话 bot 字段时 set；skill_loader 的
# get_skill_metadata / format_skills_xml 读到非空才切 bot 视角。线程/任务安全。
_bot_scope: ContextVar[Optional[str]] = ContextVar("_bot_scope", default=None)


@dataclass
class SkillInfo:
    name: str
    description: str
    location: str
    content: str


SKILL_DIRS = [
    os.path.expanduser("~/.opencode/skills"),
    os.path.expanduser("~/.agents/skills"),
    # ponytail: 部分 skill 目录是 symlink，同时搜索真实路径
    os.path.expanduser("~/.config/opencode/.opencode/skills"),
    os.path.expanduser("~/.config/opencode/.agents/skills"),
    # 项目内置 skills（hermes 模式）：skills/<category>/<name>/SKILL.md
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "skills"),
]


def state_skill_dirs() -> List[str]:
    """小雷版自己的 Skill 目录 `~/.xiaolei/skills`（XIAOLEI_STATE_DIR 可覆盖）。

    2026-11-14: 目录早就存在（V2 外置迁移时建的），但 SKILL_DIRS 是 import 期
    固化的字面量列表，从没把外置目录算进来 → 用户把 SKILL.md 放进去完全不被发现。
    这里**调用时**解析（不 import 期固化，hermetic 测试改 env 才生效）。
    """
    try:
        from core.paths import data_path
        return [str(data_path("skills"))]
    except Exception as e:  # pragma: no cover - paths 缺失时降级
        logger.debug(f"state skill dir 解析失败 (skip): {e}")
        return []


def all_skill_dirs() -> List[str]:
    """扫描根目录全集：兼容目录 + 外置状态目录（去重保序）。"""
    out: List[str] = []
    for d in list(SKILL_DIRS) + state_skill_dirs():
        if d and d not in out:
            out.append(d)
    return out

_singleton: Optional[Dict[str, SkillInfo]] = None


def discover_skills(force_reload: bool = False, pm_provided: Any = None) -> Dict[str, SkillInfo]:
    """Scan skill dirs for SKILL.md files. Results cached after first call.

    ponytail (用户定调): skill 可从三处挂载:
    1. 默认 SKILL_DIRS (内置 OpenCode path, 向后兼容)
    2. PluginManager.register_skill_provider 的注册目录 (user / builtin trust)
    合并去 dup。pm_provided 传值时用它, 否则用全局 singleton。
    """
    global _singleton
    if _singleton is not None and not force_reload:
        return _singleton

    skills: Dict[str, SkillInfo] = {}
    all_dirs = all_skill_dirs()

    # PluginManager 侧 skill provider 目录 (user / builtin trust)
    # 传参注入 > 单例兜底 — 允许测试 / 明确调用方不走全局 singleton
    pms: List[Any] = []
    if pm_provided is not None:
        pms = [pm_provided]
    else:
        try:
            from core.plugin_registry import get_plugin_manager
            pms = [get_plugin_manager()]
        except Exception as e:
            logger.debug(f"PluginManager skill providers scan fail (skip): {e}")

    for pm in pms:
        try:
            pm.discover(force=True) if hasattr(pm, "_manifests") and not pm._manifests else None
            for sp in pm.get_skill_providers():
                path = str(sp.dir_path)
                if path not in all_dirs:
                    all_dirs.append(path)
        except Exception as e:
            logger.debug(f"PluginManager skill provider scan fail (skip): {e}")

    for base_dir in all_dirs:
        if not os.path.isdir(base_dir):
            continue
        for root, dirs, files in os.walk(base_dir, followlinks=True):
            for f in files:
                if f == "SKILL.md":
                    path = os.path.join(root, f)
                    skill = _parse_skill(path)
                    if skill:
                        skills[skill.name] = skill
    _singleton = skills
    return skills


def _parse_skill(path: str) -> Optional[SkillInfo]:
    try:
        with open(path) as fh:
            content = fh.read()
    except Exception:
        return None

    m = re.match(r'^---\s*\n(.*?)\n---', content, re.DOTALL)
    if not m:
        return None

    frontmatter: Dict[str, str] = {}
    for line in m.group(1).strip().split("\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            frontmatter[k.strip()] = v.strip()

    name = frontmatter.get("name", "")
    description = frontmatter.get("description", "")
    if not name:
        return None

    body = content[m.end():].strip()
    return SkillInfo(name=name, description=description, location=path, content=body)


def format_skills_xml(skills: Dict[str, SkillInfo]) -> str:
    """OpenCode-style XML listing for system prompt."""
    if not skills:
        return ""
    lines = [
        "Skills provide specialized instructions and workflows for specific tasks.",
        "Use the skill tool to load a skill when a task matches its description.",
        "<available_skills>",
    ]
    for s in sorted(skills.values(), key=lambda x: x.name):
        lines.append(f"  <skill>")
        lines.append(f"    <name>{s.name}</name>")
        # 修复提示注入风险：将 description 中的 XML 特殊字符转义
        safe_desc = xml_escape.escape(str(s.description))
        lines.append(f"    <description>{safe_desc}</description>")
        lines.append(f"    <location>file://{s.location}</location>")
        lines.append(f"  </skill>")
    lines.append("</available_skills>")
    return "\n".join(lines)


# ── 2026-12-02 T4: per-bot SKILL.md 库（对标 OpenMausBot server/skills.ts） ──────
# 位置：state skills 根下的子目录 `~/.xiaolei/skills/<bot_id>/SKILL.md`。
# 同名 skill 的 bot 目录覆盖 base（bot 专属优先）；bot 目录缺失 = 静默跳过（不报错、
# 不影响全量发现）。set_bot_scope 供 chat_handler / session 构造器按会话 bot 字段调用。

def set_bot_scope(bot_id: Optional[str]) -> Any:
    """把当前上下文（线程/asyncio 任务）的 skill 视角钉到某 bot。

    传 None / 空串 = 取消 bot 过滤（回全量）。返回 context var token，
    调用方可在 try/finally 里 reset() 还原 —— 与 ContextVar 标准用法一致。
    """
    return _bot_scope.set(bot_id or None)


def clear_bot_scope() -> None:
    _bot_scope.set(None)


def _state_skills_root() -> Optional[str]:
    """state skills 根目录（`~/.xiaolei/skills`，XIAOLEI_STATE_DIR 可覆盖）。

    解析失败返回 None（不阻断）。"""
    try:
        from core.paths import data_path
        return str(data_path("skills"))
    except Exception:
        return None


def discover_bot_skills(bot_id: str) -> Dict[str, SkillInfo]:
    """只扫某 bot 子目录下的 SKILL.md（`~/.xiaolei/skills/<bot_id>/…/SKILL.md`）。

    目录不存在 → 返回空 dict（不报错，per spec「缺失时降级不报错」）。
    """
    if not bot_id:
        return {}
    root = _state_skills_root()
    if not root:
        return {}
    bot_dir = os.path.join(root, str(bot_id))
    if not os.path.isdir(bot_dir):
        return {}
    out: Dict[str, SkillInfo] = {}
    for root_dir, _dirs, files in os.walk(bot_dir, followlinks=True):
        for f in files:
            if f == "SKILL.md":
                path = os.path.join(root_dir, f)
                skill = _parse_skill(path)
                if skill:
                    out[skill.name] = skill
    return out


def discover_skills_for_bot(
    bot_id: str,
    base: Optional[Dict[str, SkillInfo]] = None,
    pm_provided: Any = None,
    force_reload: bool = False,
) -> Dict[str, SkillInfo]:
    """全量 base skills + 该 bot 专属 skills 的并集（bot 同名覆盖 base）。

    base=None 时自动 discover_skills()。bot 目录缺失 = 仅 base（降级不报错）。
    """
    base_skills = base if base is not None else discover_skills(
        force_reload=force_reload, pm_provided=pm_provided
    )
    bot_skills = discover_bot_skills(bot_id) if bot_id else {}
    merged: Dict[str, SkillInfo] = dict(base_skills)
    for name, info in bot_skills.items():
        merged[name] = info  # bot 专属优先（同名覆盖 base）
    return merged


def format_skills_xml_for_bot(
    base: Dict[str, SkillInfo],
    bot_id: str,
    pm_provided: Any = None,
) -> str:
    """渲染带 bot 节的 XML：base skills + `<bot_skills bot="...">` 一节。

    bot 目录缺失时只渲染 base（不报错）。"""
    merged = discover_skills_for_bot(bot_id, base=base, pm_provided=pm_provided)
    if not merged:
        return ""
    lines = [
        "Skills provide specialized instructions and workflows for specific tasks.",
        "Use the skill tool to load a skill when a task matches its description.",
        "<available_skills>",
    ]
    # base 节（排除被 bot 覆盖的同名）
    bot_overrides = set(discover_bot_skills(bot_id).keys()) if bot_id else set()
    base_items = [s for s in merged.values() if s.name not in bot_overrides]
    bot_items = [s for s in merged.values() if s.name in bot_overrides]
    for s in sorted(base_items, key=lambda x: x.name):
        lines.append("  <skill>")
        lines.append(f"    <name>{s.name}</name>")
        lines.append(f"    <description>{xml_escape.escape(str(s.description))}</description>")
        lines.append(f"    <location>file://{s.location}</location>")
        lines.append("  </skill>")
    if bot_items:
        lines.append(f'  <bot_skills bot="{xml_escape.escape(str(bot_id))}">')
        for s in sorted(bot_items, key=lambda x: x.name):
            lines.append("    <skill>")
            lines.append(f"      <name>{s.name}</name>")
            lines.append(f"      <description>{xml_escape.escape(str(s.description))}</description>")
            lines.append(f"      <location>file://{s.location}</location>")
            lines.append("    </skill>")
        lines.append("  </bot_skills>")
    lines.append("</available_skills>")
    return "\n".join(lines)


# ── 系统提示元数据入口（react_core.py 调用；2026-12-02 补齐 —— 此前缺失导致 ImportError）──

def get_skill_metadata() -> str:
    """渲染当前上下文的 skills XML，供系统提示注入。

    若当前 ContextVar 设了 bot scope（chat_handler / session 构造器 set 过），
    走 bot 视角（base + bot 节）；否则走全量。缺目录 / 无 skill → 返回 ""（不报错）。
    """
    try:
        base = discover_skills()
        bot_id = _bot_scope.get()
        if bot_id:
            return format_skills_xml_for_bot(base, bot_id)
        return format_skills_xml(base)
    except Exception as _e:
        logger.debug(f"skill metadata 渲染失败 (skip): {_e}")
        return ""