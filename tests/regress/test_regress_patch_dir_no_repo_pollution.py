"""回归守卫: 写文件的"撤销备份"补丁不得污染仓库 (2026-10-19)。

## 问题

`tool_registry._save_patch` 每次 write_file/edit_file 成功后都会把 unified diff
落盘，原实现写死相对路径 `Path("artifacts/patches")`，即**按进程 CWD** 解析。
pytest 的 CWD 是仓库根 → 每跑一次全量测试就在仓库里堆几百个 .patch
（实测累积 509 个，打开一看全是 `pytest-of-Admin/...` 临时目录路径的 diff）：

  - 污染 `git status`（未跟踪文件上千）；
  - 违反 AGENTS.md "禁止在测试中真实写生产目录"；
  - 被误当成"项目产物"提交进 git。

## 修法（两轮）

1. 2026-10-19 第一轮：改成可重定向的模块常量 + conftest 夹具重定向到 tmp_path。
2. 2026-10-19 第二轮（本守卫钉住的最终形态）：落点归到**用户态**
   `core.patches.patch_dir()` = `state_dir()/patches`，`state_dir()` 认
   `XIAOLEI_STATE_DIR`（`_hermetic_environment` 每测试指向临时目录）→ 天然隔离，
   不再需要额外夹具；同时补上 `.orig` 改前快照与 `core.patches` 读侧（列表/回滚）。

## 守卫

- 补丁目录必须指向 `XIAOLEI_STATE_DIR` 底下，**不能**是仓库内的任何路径；
- 真实触发一次 write_file 后，仓库内不得出现 `artifacts/patches/` 补丁；
- 补丁仍然真的生成了（隔离不等于功能失效）。
"""
from pathlib import Path

import pytest

from core import patches
from core.multi_agent_v2.tools import tool_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_patch_dir_is_outside_repo():
    """补丁目录必须在用户态状态目录下, 不在仓库里、也不在真实家目录里。"""
    d = patches.patch_dir().resolve()
    assert REPO_ROOT.resolve() not in d.parents, (
        f"补丁目录仍指向仓库内 ({d}) — 全量测试会继续往仓库堆 .patch")
    real_state = (Path.home() / ".xiaolei").resolve()
    assert real_state not in d.parents, (
        f"补丁目录指向真实状态目录 ({d}) — 测试隔离失效, 会污染用户数据")


@pytest.mark.asyncio
async def test_write_file_does_not_pollute_repo(tmp_path):
    """真实写一次文件: 补丁必须生成, 但仓库里一个也不能多。"""
    repo_patches = REPO_ROOT / "artifacts" / "patches"
    before = len(list(repo_patches.glob("*.patch"))) if repo_patches.is_dir() else 0

    result = await tool_registry._handle_write_file(
        {"path": str(tmp_path / "deliverable.md"), "content": "# 报告\n正文\n"})
    assert result.get("ok") is True

    after = len(list(repo_patches.glob("*.patch"))) if repo_patches.is_dir() else 0
    assert after == before, f"写文件把补丁写进了仓库: {before} → {after}"

    # 功能未失效: 补丁确实落在隔离目录里 (且带 .orig 快照)
    generated = list(patches.patch_dir().glob("*.patch"))
    assert generated, "补丁没有生成 — 隔离把功能改坏了"
    assert generated[0].with_suffix(patches.ORIG_SUFFIX).exists(), "缺少 .orig 快照"
