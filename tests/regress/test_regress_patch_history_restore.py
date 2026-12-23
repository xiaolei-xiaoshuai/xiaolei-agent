"""回归守卫: 撤销备份的**读侧** — 列表 / 精确回滚 (2026-10-19 补全)。

## 问题（补全前）

`_save_patch` 从 P3-遗留2 起就记录每次 write_file/edit_file 的 diff，但
**只有写没有读**：全仓没有任何代码读 `artifacts/patches/`，`/undo` 只回退
对话历史、与文件无关。于是"撤销备份"名不副实——备了没法用。而且那个 diff 用
`"\\n".join(difflib.unified_diff(..., lineterm=""))` 写出，内容行自带换行 →
磁盘上每行之间多一个空行，`patch(1)` / `git apply` 都吃不下。

## 补全

  - `core.patches.save_patch`：落 `.patch`（人类可读 diff）+ `.orig`（改前快照）；
  - `core.patches.list_patches / resolve / restore`：读侧（列表 + 精确回滚）；
  - 回滚以 `.orig` 为准（不靠反向打补丁）；
  - 回滚本身也先落一组补丁 → 回滚可再回滚；
  - 目标在补丁之后又被改过 → 必须 `--force` 才覆盖；
  - 记录"新建"的补丁 → 回滚 = 删除该文件。

## 守卫

下面每条断言对应上面一条语义，抽掉即红。
"""
import time

import pytest

from core import patches
from core.multi_agent_v2.tools.tool_registry import _handle_edit_file, _handle_write_file

pytestmark = pytest.mark.asyncio


def _newest():
    return patches.list_patches(1)[0]


async def test_edit_then_restore_round_trip(tmp_path):
    """改文件 → 列表看得到 → 回滚 → 内容精确回到改前"""
    f = tmp_path / "doc.md"
    f.write_text("原始内容 A\n第二行\n", encoding="utf-8")

    await _handle_edit_file({"path": str(f), "old_string": "原始内容 A",
                             "new_string": "被改坏的内容 B", "replace_all": False})
    assert "B" in f.read_text(encoding="utf-8")

    entry = _newest()
    assert entry["target"] == str(f)
    assert entry["restorable"] and entry["orig"] is not None
    assert entry["adds"] >= 1 and entry["dels"] >= 1

    r = patches.restore("latest")
    assert r["ok"] and r["action"] == "restored"
    assert f.read_text(encoding="utf-8") == "原始内容 A\n第二行\n"


async def test_restore_is_itself_undoable(tmp_path):
    """回滚动作本身也落一组补丁 → 可以把"回滚"再回滚回去"""
    f = tmp_path / "doc.md"
    f.write_text("v1\n", encoding="utf-8")
    await _handle_edit_file({"path": str(f), "old_string": "v1", "new_string": "v2",
                             "replace_all": False})
    n_before = len(patches.list_patches(100))

    r = patches.restore("latest")
    assert r["ok"]

    entries = patches.list_patches(100)
    assert len(entries) == n_before + 1, "回滚没有留下可回滚的补丁"
    top = entries[0]
    assert top["session"] == patches.RESTORE_SESSION
    # 再回滚这一组 → 回到 v2
    assert patches.restore("latest")["ok"]
    assert f.read_text(encoding="utf-8") == "v2\n"


async def test_restore_requires_force_when_file_changed_since(tmp_path):
    """目标在补丁之后又被改过 → 拒绝回滚, 要求 --force"""
    f = tmp_path / "doc.md"
    f.write_text("old\n", encoding="utf-8")
    await _handle_edit_file({"path": str(f), "old_string": "old", "new_string": "new",
                             "replace_all": False})

    time.sleep(1.1)                      # 让 mtime 明确晚于补丁 (>+1s)
    f.write_text("用户后来自己改的\n", encoding="utf-8")

    r = patches.restore("latest")
    assert not r["ok"] and r.get("needs_force"), f"未拦截后续改动: {r}"
    assert f.read_text(encoding="utf-8") == "用户后来自己改的\n", "拒绝时不得写入"

    r2 = patches.restore("latest", force=True)
    assert r2["ok"]
    assert f.read_text(encoding="utf-8") == "old\n"


async def test_restore_of_creation_deletes_file(tmp_path):
    """记录"新建"的补丁 → 回滚 = 删除该文件"""
    f = tmp_path / "created.md"
    r0 = await _handle_write_file({"path": str(f), "content": "新写的\n"})
    assert r0["ok"]
    assert f.exists()

    entry = _newest()
    assert entry["is_create"], "新建文件的补丁应被识别为 create"

    r = patches.restore("latest")
    assert r["ok"] and r["action"] == "deleted"
    assert not f.exists()


async def test_resolve_by_index_and_prefix(tmp_path):
    """定位方式: 序号 (1 = 最新) / 名字前缀 / latest"""
    f = tmp_path / "doc.md"
    f.write_text("a\n", encoding="utf-8")
    await _handle_edit_file({"path": str(f), "old_string": "a", "new_string": "b",
                             "replace_all": False})
    await _handle_edit_file({"path": str(f), "old_string": "b", "new_string": "c",
                             "replace_all": False})

    entries = patches.list_patches(10)
    assert len(entries) >= 2
    assert patches.resolve("1") == entries[0]["patch"]
    assert patches.resolve(entries[1]["name"]) == entries[1]["patch"]
    assert patches.resolve(entries[0]["stem"][:10]) == entries[0]["patch"]
    assert patches.resolve("latest") == entries[0]["patch"]
    assert patches.resolve("不存在的名字") is None


async def test_list_filter_and_prune(tmp_path):
    """路径过滤 + 超量淘汰 (只留最新 N 组)"""
    keep = patches.KEEP_GROUPS
    # 造 3 组不同文件的补丁, 过滤只看其中一个
    for name in ("alpha", "beta", "alpha"):
        p = tmp_path / f"{name}.txt"
        p.write_text("x\n", encoding="utf-8")
        await _handle_edit_file({"path": str(p), "old_string": "x", "new_string": "y",
                                 "replace_all": False})

    hits = patches.list_patches(10, path_filter="alpha")
    assert len(hits) == 2
    assert all("alpha" in e["target"] for e in hits)

    # 淘汰: 临时把保留数压到 2 → 只应剩 2 组
    try:
        patches.KEEP_GROUPS = 2
        removed = patches.prune()
        assert removed >= 1
        assert len(patches.list_patches(100)) == 2
    finally:
        patches.KEEP_GROUPS = keep


async def test_no_orig_when_old_format(tmp_path):
    """老格式补丁 (只有 .patch 没有 .orig) → 明确报不可回滚, 而不是静默乱写"""
    f = tmp_path / "doc.md"
    f.write_text("current\n", encoding="utf-8")
    d = patches.patch_dir()
    d.mkdir(parents=True, exist_ok=True)
    legacy = d / "20200101_000000_nosession_deadbeef.patch"
    legacy.write_text(f"--- {f}\n+++ {f} (edited)\n@@ -1 +1 @@\n-current\n+old\n",
                      encoding="utf-8")

    r = patches.restore(legacy.name)
    assert not r["ok"]
    assert "无法回滚" in r["message"]
    assert f.read_text(encoding="utf-8") == "current\n"


async def test_two_edits_in_same_second_do_not_overwrite(tmp_path):
    """同一秒内连续改同一文件 → 两组补丁都要留下 (文件名带微秒, 不互相覆盖)"""
    f = tmp_path / "doc.md"
    f.write_text("a\n", encoding="utf-8")
    await _handle_edit_file({"path": str(f), "old_string": "a", "new_string": "b",
                             "replace_all": False})
    await _handle_edit_file({"path": str(f), "old_string": "b", "new_string": "c",
                             "replace_all": False})

    entries = patches.list_patches(10)
    assert len(entries) == 2, f"同秒两次改动被覆盖了: {[e['name'] for e in entries]}"
    # 最新那组的改前快照 = "b\n" (第一次改完的样子)
    assert entries[0]["orig"].read_text(encoding="utf-8") == "b\n"
    assert entries[1]["orig"].read_text(encoding="utf-8") == "a\n"
