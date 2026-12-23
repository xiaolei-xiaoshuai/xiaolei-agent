"""守卫: `~/.xiaolei/skills/` 必须被 Skill 扫描（外置迁移漏接的那一段）。

2026-11-14 现场: 用户把数据全迁到外置 `~/.xiaolei/`，`~/.xiaolei/skills/` 目录也早
建好了，但 `skill_loader.SKILL_DIRS` 是 import 期固化的字面量列表（只有 OpenCode /
agents / 仓库 skills/ 三处），**从没把外置目录算进来** → 用户把 SKILL.md 放进去
完全不被发现，agent 也就永远说「没这个 skill」。

修法: `state_skill_dirs()` 调用时经 `core.paths.data_path("skills")` 解析
（XIAOLEI_STATE_DIR 可覆盖，hermetic 测试生效），并入 `all_skill_dirs()`。
"""
import os
import re

from core.multi_agent_v2.skills import skill_loader


def _write_skill(root, rel, name, desc="测试用技能"):
    d = os.path.join(str(root), rel, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as fh:
        fh.write(f"---\nname: {name}\ndescription: {desc}\n---\n\n正文：照这个做。\n")
    return d


def test_state_skill_dir_is_in_scan_roots(tmp_path, monkeypatch):
    state = tmp_path / "xiaolei"
    skills = state / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(state))

    roots = skill_loader.all_skill_dirs()
    assert str(skills) in roots, "~/.xiaolei/skills 必须进扫描根"


def test_skill_dropped_into_state_dir_is_discovered(tmp_path, monkeypatch):
    state = tmp_path / "xiaolei"
    (state / "skills").mkdir(parents=True)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(state))
    _write_skill(state / "skills", "demo", "state-demo-skill")

    skill_loader.discover_skills(force_reload=True)
    got = skill_loader.discover_skills(force_reload=True)
    assert "state-demo-skill" in got
    assert got["state-demo-skill"].description == "测试用技能"
    # 必须出现在系统提示的 <available_skills> 清单里
    xml = skill_loader.format_skills_xml(got)
    assert "state-demo-skill" in xml


def test_nested_category_layout_also_works(tmp_path, monkeypatch):
    state = tmp_path / "xiaolei"
    (state / "skills").mkdir(parents=True)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(state))
    _write_skill(state / "skills", "analysis/sub", "nested-skill")

    got = skill_loader.discover_skills(force_reload=True)
    assert "nested-skill" in got


def test_missing_state_dir_does_not_break_discovery(tmp_path, monkeypatch):
    """目录不存在时扫描要静默跳过（新机器 / 未迁移场景）。"""
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "nope"))
    got = skill_loader.discover_skills(force_reload=True)
    assert isinstance(got, dict)


def test_no_production_import_of_retired_plugins_package():
    """仓库 `plugins/` 已退役（目录不存在）—— 任何 `from plugins.x import` 都会
    ModuleNotFoundError。2026-11-14 实际踩到: cli/handlers/session_handler.py 的
    `/skill`、`/skill reload` 全走 `plugins.skill_loader` → 整条命令不可用。"""
    import glob

    bad = []
    for pattern in ("cli/**/*.py", "core/**/*.py"):
        for path in glob.glob(pattern, recursive=True):
            with open(path, encoding="utf-8") as fh:
                for i, line in enumerate(fh, 1):
                    if re.search(r"^\s*(from|import)\s+plugins(\.|\s|$)", line):
                        bad.append(f"{path}:{i}: {line.strip()}")
    assert not bad, "生产代码仍在 import 已退役的 plugins 包:\n" + "\n".join(bad)
