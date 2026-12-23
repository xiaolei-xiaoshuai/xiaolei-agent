"""项目级长期记忆 — V1/V2 注入链测试。"""

from __future__ import annotations

import asyncio

import pytest

from core.memory import project_memory as pm
from core.memory.coordinator import MemoryCoordinator
from core.memory.memory_middleware import MemoryMiddleware


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    pm.set_projects_root(str(tmp_path / "projects"))
    monkeypatch.setenv("XIAOLEI_PROJECT_MEMORY_MIRROR", "0")
    yield
    pm.reset_projects_root()


def test_v1_injects_project_block(tmp_path):
    pm.save_memory("project", "V1注入测试", "这条应出现在 V1 上下文里。")
    mw = MemoryMiddleware()
    result = asyncio.run(mw.get_user_context("u1", "hi"))
    assert "【项目记忆】" in result
    assert "V1注入测试" in result


def test_v2_injects_and_mtime_invalidates_cache(tmp_path):
    pm.save_memory("project", "V2初始", "初始内容。")
    coord = MemoryCoordinator()
    r1 = asyncio.run(coord.get_context_for_llm("u1", "hi"))
    assert "<memory type=project>" in r1
    assert "V2初始" in r1

    # 文件改动 → mtime 变 → 缓存失效 → 新内容注入
    pm.save_memory("project", "V2新增", "后加的内容。")
    r2 = asyncio.run(coord.get_context_for_llm("u1", "hi"))
    assert "V2新增" in r2


def test_v2_budget_respected(tmp_path):
    for i in range(20):
        pm.save_memory("reference", f"条目{i}", "很长的摘要内容" * 10)
    coord = MemoryCoordinator()
    r = asyncio.run(coord.get_context_for_llm("u1", "hi"))
    block = r.split("<memory type=project>")[1].split("</memory>")[0]
    assert len(block) <= 4200  # 4000 + <memory> 标签 + 截断说明


def test_no_project_returns_empty(tmp_path):
    mw = MemoryMiddleware()
    result = asyncio.run(mw.get_user_context("u1", "hi"))
    assert "【项目记忆】" not in result
