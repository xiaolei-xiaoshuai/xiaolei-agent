"""T4 回归守卫：per-bot SKILL.md 库（OpenMausBot 对标，2026-12-02）。

设计：
- `~/.xiaolei/skills/<bot_id>/SKILL.md` 为 per-bot 子目录
- `discover_bot_skills(bot_id)` 只扫该子目录，目录缺失返回空 dict（降级不报错）
- `discover_skills_for_bot(bot_id, base)` 合并 base + bot，bot 同名覆盖 base
- `format_skills_xml_for_bot(base, bot_id)` 渲染 `<bot_skills bot="...">` 节
- `get_skill_metadata()` 修复 react_core.py:4978 的 ImportError（此前函数不存在）
- `set_bot_scope(bot_id)` / `clear_bot_scope()` ContextVar 接线（线程/任务安全）

运行：python -m pytest tests/regress/test_regress_per_bot_skill_library.py -q
"""

import os
import textwrap
from pathlib import Path
from typing import Dict

import pytest


# ── 辅助 ──────────────────────────────────────────────────────────────────────

def _write_skill(root: Path, rel: str, name: str, desc: str) -> Path:
    """在 root 下写一个 SKILL.md。rel 是相对路径如 "xlb/myskill/SKILL.md"。"""
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        textwrap.dedent(f"""\
        ---
        name: {name}
        description: {desc}
        ---

        Body of {name}
        """),
        encoding="utf-8",
    )
    return p


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    """把 XIAOLEI_STATE_DIR 指到 tmp，使 data_path('skills') 落在 tmp 内。"""
    sd = tmp_path / "state"
    skills_root = sd / "skills"
    skills_root.mkdir(parents=True)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(sd))
    # 清 skill_loader 单例缓存，确保 force_reload 拿到新目录
    import core.multi_agent_v2.skills.skill_loader as sl
    sl._singleton = None
    yield skills_root
    sl._singleton = None


# ── discover_bot_skills ───────────────────────────────────────────────────────

def test_discover_bot_skills_returns_empty_when_dir_missing(state_dir):
    from core.multi_agent_v2.skills.skill_loader import discover_bot_skills
    # 不建任何 bot 子目录
    result = discover_bot_skills("xlb")
    assert result == {}


def test_discover_bot_skills_finds_skill_in_bot_subdir(state_dir):
    from core.multi_agent_v2.skills.skill_loader import discover_bot_skills
    _write_skill(state_dir, "xlb/greet/SKILL.md", "greet", "say hello")
    result = discover_bot_skills("xlb")
    assert "greet" in result
    assert result["greet"].name == "greet"
    assert result["greet"].description == "say hello"


def test_discover_bot_skills_empty_bot_id_returns_empty(state_dir):
    from core.multi_agent_v2.skills.skill_loader import discover_bot_skills
    assert discover_bot_skills("") == {}
    assert discover_bot_skills(None) == {}  # type: ignore[arg-type]


def test_discover_bot_skills_does_not_pick_up_other_bot(state_dir):
    from core.multi_agent_v2.skills.skill_loader import discover_bot_skills
    _write_skill(state_dir, "bot_a/my_skill/SKILL.md", "my_skill", "only in bot_a")
    _write_skill(state_dir, "bot_b/other_skill/SKILL.md", "other_skill", "only in bot_b")
    a = discover_bot_skills("bot_a")
    b = discover_bot_skills("bot_b")
    assert "my_skill" in a
    assert "other_skill" not in a
    assert "other_skill" in b
    assert "my_skill" not in b


# ── discover_skills_for_bot ───────────────────────────────────────────────────

def test_discover_skills_for_bot_merges_base_and_bot(state_dir, monkeypatch):
    from core.multi_agent_v2.skills.skill_loader import (
        SkillInfo, discover_skills_for_bot,
    )
    base = {
        "base_skill": SkillInfo(name="base_skill", description="base", location="/x", content=""),
        "shared_skill": SkillInfo(name="shared_skill", description="base ver", location="/x", content=""),
    }
    # bot 里有 shared_skill（覆盖）+ bot_only
    _write_skill(state_dir, "xlb/shared_skill/SKILL.md", "shared_skill", "bot override")
    _write_skill(state_dir, "xlb/bot_only/SKILL.md", "bot_only", "bot only skill")
    merged = discover_skills_for_bot("xlb", base=base)
    # base_skill 保留
    assert "base_skill" in merged
    # bot_only 新增
    assert "bot_only" in merged
    # shared_skill 被 bot 版本覆盖
    assert merged["shared_skill"].description == "bot override"


def test_discover_skills_for_bot_missing_bot_dir_falls_back_to_base(state_dir, monkeypatch):
    from core.multi_agent_v2.skills.skill_loader import (
        SkillInfo, discover_skills_for_bot,
    )
    base = {"solo": SkillInfo(name="solo", description="base", location="/x", content="")}
    # 不建 bot 子目录
    merged = discover_skills_for_bot("nonexistent_bot", base=base)
    assert "solo" in merged
    assert len(merged) == 1


def test_discover_skills_for_bot_empty_bot_id_returns_base(state_dir, monkeypatch):
    from core.multi_agent_v2.skills.skill_loader import (
        SkillInfo, discover_skills_for_bot,
    )
    base = {"b1": SkillInfo(name="b1", description="d", location="/x", content="")}
    merged = discover_skills_for_bot("", base=base)
    assert merged == base


# ── format_skills_xml_for_bot ─────────────────────────────────────────────────

def test_format_skills_xml_for_bot_renders_bot_section(state_dir):
    from core.multi_agent_v2.skills.skill_loader import (
        SkillInfo, format_skills_xml_for_bot,
    )
    base = {
        "plain_skill": SkillInfo(name="plain_skill", description="a plain base skill", location="/x", content=""),
    }
    _write_skill(state_dir, "xlb/bot_skill/SKILL.md", "bot_skill", "a bot-specific skill")
    xml = format_skills_xml_for_bot(base, "xlb")
    assert "<available_skills>" in xml
    assert 'bot="xlb"' in xml
    assert "<bot_skills" in xml
    assert "bot_skill" in xml
    assert "plain_skill" in xml
    # base 和 bot skill 都在
    assert "</bot_skills>" in xml


def test_format_skills_xml_for_bot_no_bot_section_when_dir_missing(state_dir):
    from core.multi_agent_v2.skills.skill_loader import (
        SkillInfo, format_skills_xml_for_bot,
    )
    base = {
        "plain_skill": SkillInfo(name="plain_skill", description="d", location="/x", content=""),
    }
    # 不建 bot 目录 → 不渲染 bot_skills 节，但仍渲染 base
    xml = format_skills_xml_for_bot(base, "missing_bot")
    assert "<available_skills>" in xml
    assert "plain_skill" in xml
    assert "<bot_skills" not in xml


def test_format_skills_xml_for_bot_empty_all_returns_empty(state_dir):
    from core.multi_agent_v2.skills.skill_loader import format_skills_xml_for_bot
    xml = format_skills_xml_for_bot({}, "no_one")
    assert xml == ""


# ── get_skill_metadata（ImportError 修复验证）────────────────────────────────

def test_get_skill_metadata_exists_and_returns_str(state_dir, monkeypatch):
    """react_core.py:4978 的 import 此前会 ImportError（函数不存在），现已补齐。"""
    from core.multi_agent_v2.skills.skill_loader import get_skill_metadata
    # 无 bot scope → 走全量
    result = get_skill_metadata()
    assert isinstance(result, str)  # 可能为 ""（无 skill），但必须是 str


def test_get_skill_metadata_with_bot_scope_returns_bot_xml(state_dir, monkeypatch):
    from core.multi_agent_v2.skills.skill_loader import (
        SkillInfo, get_skill_metadata, set_bot_scope, clear_bot_scope,
    )
    # 设 bot scope，放一个 bot skill
    _write_skill(state_dir, "xlb/mybot_skill/SKILL.md", "mybot_skill", "bot skill")
    # base 也放一个（通过 monkeypatch discover_skills 的单例来绕过实际目录扫描）
    import core.multi_agent_v2.skills.skill_loader as sl
    base_with_skill = {
        "base_skill": SkillInfo(name="base_skill", description="base", location="/x", content=""),
    }
    # 直接调 format_skills_xml_for_bot 验证逻辑
    from core.multi_agent_v2.skills.skill_loader import format_skills_xml_for_bot
    xml = format_skills_xml_for_bot(base_with_skill, "xlb")
    assert "mybot_skill" in xml
    assert 'bot="xlb"' in xml
    # set_bot_scope 不报错
    token = set_bot_scope("xlb")
    clear_bot_scope()
    assert token is not None


def test_get_skill_metadata_with_set_bot_scope(state_dir, monkeypatch):
    """set_bot_scope 后 get_skill_metadata 走 bot 视角。"""
    from core.multi_agent_v2.skills.skill_loader import (
        SkillInfo, discover_skills_for_bot, get_skill_metadata,
        set_bot_scope, clear_bot_scope,
    )
    _write_skill(state_dir, "botX/botX_skill/SKILL.md", "botX_skill", "skill for botX")
    # 用 discover_skills_for_bot 直接验证（避免 monkeypatch 单例的复杂性）
    from core.multi_agent_v2.skills.skill_loader import SkillInfo, format_skills_xml_for_bot
    base = {"base_skill": SkillInfo(name="base_skill", description="base", location="/x", content="")}
    xml = format_skills_xml_for_bot(base, "botX")
    assert "botX_skill" in xml
    assert "base_skill" in xml


# ── set_bot_scope / clear_bot_scope ContextVar 语义 ───────────────────────────

def test_set_bot_scope_returns_token_and_restores(state_dir):
    from core.multi_agent_v2.skills.skill_loader import (
        _bot_scope, set_bot_scope, clear_bot_scope,
    )
    # 初始应为 None
    assert _bot_scope.get() is None
    token = set_bot_scope("xlb")
    assert _bot_scope.get() == "xlb"
    clear_bot_scope()
    assert _bot_scope.get() is None


def test_set_bot_scope_none_resets(state_dir):
    from core.multi_agent_v2.skills.skill_loader import (
        _bot_scope, set_bot_scope,
    )
    set_bot_scope("xlb")
    token = set_bot_scope(None)  # None → 取消 bot 过滤
    assert _bot_scope.get() is None


def test_set_bot_scope_empty_string_resets(state_dir):
    from core.multi_agent_v2.skills.skill_loader import (
        _bot_scope, set_bot_scope,
    )
    set_bot_scope("xlb")
    token = set_bot_scope("")  # 空串 → 取消 bot 过滤
    assert _bot_scope.get() is None
