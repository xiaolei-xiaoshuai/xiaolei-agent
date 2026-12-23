"""项目级长期记忆 — 主模块单测（不碰真实 ~/.xiaolei）。"""

from __future__ import annotations

import os

import pytest

from core.memory import project_memory as pm


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """把项目根钉到临时目录，镜像关掉（镜像单独测）。"""
    pm.set_projects_root(str(tmp_path / "projects"))
    monkeypatch.setenv("XIAOLEI_PROJECT_MEMORY_MIRROR", "0")
    yield
    pm.reset_projects_root()


def test_project_id_for_chinese_and_collision(tmp_path):
    a = pm.project_id_for(str(tmp_path / "小雷版agent"))
    b = pm.project_id_for(str(tmp_path / "小雷版agent"))
    c = pm.project_id_for(str(tmp_path / "其他项目"))
    assert a == b
    assert a != c
    # basename 中文保留、无路径分隔符、带 8 位 hash
    assert "小雷版agent" in a
    assert "/" not in a and "\\" not in a
    assert len(a.rsplit("-", 1)[1]) == 8


def test_paths_root_lazy_and_override(monkeypatch, tmp_path):
    custom = tmp_path / "custom_root"
    pm.set_projects_root(str(custom))
    assert pm.projects_root() == custom
    # env 覆盖（setter 清空后生效）
    pm.reset_projects_root()
    monkeypatch.setenv("XIAOLEI_PROJECTS_ROOT", str(tmp_path / "env_root"))
    assert pm.projects_root() == tmp_path / "env_root"


def test_save_index_list_remove_roundtrip(tmp_path):
    pm.save_memory("project", "项目概述", "一个智能体项目。", summary="智能体项目概述")
    pm.save_memory(
        "feedback", "周报格式", "周报正文用分段文字，不用表格。\nReason: 领导在手机上看。\nScope: 汇报。",
        summary="周报用分段文字",
    )
    index = (pm.projects_root() / pm.project_id_for() / "MEMORY.md").read_text(encoding="utf-8")
    assert "项目概述" in index and "周报格式" in index
    assert len(index.splitlines()) <= pm._INDEX_MAX_LINES

    items = {m["title"]: m for m in pm.list_memories()}
    assert items["周报格式"]["category"] == "feedback"
    assert items["周报格式"]["summary"] == "周报用分段文字"
    assert "Reason:" in items["周报格式"]["content"]

    # 同 title 覆盖
    pm.save_memory("project", "项目概述", "覆盖后的内容。")
    assert "覆盖后的内容" in pm.read_memory("project")

    # 删除
    assert pm.remove_memory("feedback", "周报格式") is True
    assert pm.remove_memory("feedback", "周报格式") is False
    assert "周报格式" not in pm.refresh_index()


def test_mirror_sync_best_effort(monkeypatch, tmp_path):
    cwd = tmp_path / "workdir"
    cwd.mkdir()
    monkeypatch.setenv("XIAOLEI_PROJECT_MEMORY_MIRROR", "1")
    monkeypatch.setattr(pm, "safe_cwd", lambda: str(cwd))

    pm.save_memory("project", "镜像测试", "这条要同步到项目内。")
    mirror = cwd / ".xiaolei" / "memory"
    assert (mirror / "MEMORY.md").exists()
    assert "镜像测试" in (mirror / "project.md").read_text(encoding="utf-8")
    assert (mirror / "_README.md").exists()

    # 同步失败不影响主写入
    def _boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(pm, "sync_mirror", _boom)
    result = pm.save_memory("project", "主写不受影响", "同步爆炸也要成功写入。")
    assert result["title"] == "主写不受影响"
    assert "主写不受影响" in pm.read_memory("project")


def test_get_project_context_budget(tmp_path):
    pm.save_memory("reference", "需求位置", "需求在 TAPD。", summary="TAPD")
    ctx = pm.get_project_context(max_chars=120)
    assert len(ctx) <= 135  # 120 + 截断说明
    assert "目录" in ctx or "项目记忆索引" in ctx  # 索引在开头
    full = pm.get_project_context()
    assert "需求位置" in full and "TAPD" in full
