# tests/regress/test_regress_write_edit_patch_save.py
"""P3-遗留2 回归守卫 — write_file/edit_file 成功后落"撤销备份"补丁

根因: 遗留2 未实现，每次写入/编辑无变更记录，难以审计和回滚。
修复: _handle_write_file/_handle_edit_file 调 _save_patch，生成
      {timestamp}_{session_id}_{path_sha8}.patch。

2026-10-19 补全 (本文件同步更新):
  - 落点从"按 CWD 解析的 artifacts/patches/"改为用户态 `state_dir()/patches/`
    (原写法被 pytest 的 CWD 拖累, 每跑一次全量测试往仓库堆几百个补丁);
  - 每组补丁多落一个 `.orig` 改前快照 (回滚依据, 见 core/patches.py);
  - 目录断言改用 `core.patches.patch_dir()`, 不再读模块常量。
"""
from pathlib import Path

import pytest

from core.patches import ORIG_SUFFIX, patch_dir
from core.multi_agent_v2.tools.tool_registry import _handle_write_file, _handle_edit_file

pytestmark = pytest.mark.asyncio


def _patches():
    d = patch_dir()
    return sorted(d.glob("*.patch"), key=lambda p: p.stat().st_mtime) if d.is_dir() else []


async def test_write_file_creates_patch(tmp_path):
    """write_file 成功后生成 .patch 文件 (落在用户态补丁目录)"""
    test_file = tmp_path / "test_write.txt"
    content = "Hello World\n"

    result = await _handle_write_file({"path": str(test_file), "content": content})
    assert result["ok"] is True

    patches = _patches()
    assert len(patches) >= 1

    patch_content = patches[-1].read_text(encoding="utf-8")
    assert patch_content.startswith("--- ")
    assert "+++" in patch_content
    assert "Hello World" in patch_content


async def test_edit_file_creates_patch(tmp_path):
    """edit_file 成功后生成 .patch 文件, 且留下 .orig 改前快照"""
    test_file = tmp_path / "test_edit.txt"
    test_file.write_text("Original content\n", encoding="utf-8")

    result = await _handle_edit_file({
        "path": str(test_file),
        "old_string": "Original content",
        "new_string": "Modified content",
        "replace_all": False,
    })
    assert result["ok"] is True
    assert "diff" in result

    patches = _patches()
    assert len(patches) >= 1
    latest = patches[-1]
    patch_content = latest.read_text(encoding="utf-8")
    assert "+++" in patch_content
    assert "Original content" in patch_content or "Modified content" in patch_content
    assert "@@" in patch_content  # unified diff hunk header

    # 2026-10-19: 同名的 .orig = 改前内容 (回滚依据)
    orig = Path(str(latest)[: -len(".patch")] + ORIG_SUFFIX)
    assert orig.exists(), "缺少 .orig 快照 → 补丁不可回滚"
    assert orig.read_text(encoding="utf-8") == "Original content\n"


async def test_patch_filename_format(tmp_path):
    """patch 文件名格式: {timestamp}_{session_id}_{path_sha8}.patch"""
    test_file = tmp_path / "test_format.txt"
    test_file.write_text("test\n", encoding="utf-8")

    await _handle_edit_file({
        "path": str(test_file),
        "old_string": "test",
        "new_string": "test2",
        "replace_all": False,
    })

    name = _patches()[-1].name
    assert name.endswith(".patch")
    import re
    pattern = r'^\d{8}_\d{6}_\d{6}_(nosession|[A-Za-z0-9_]+)_[a-f0-9]{8}\.patch$'
    assert re.match(pattern, name), f"文件名不符合格式: {name}"


async def test_no_patch_when_no_change(tmp_path):
    """内容无变化时不生成 patch（去重逻辑优先返回）"""
    test_file = tmp_path / "test_nochange.txt"

    result1 = await _handle_write_file({"path": str(test_file), "content": "Same content\n"})
    result2 = await _handle_write_file({"path": str(test_file), "content": "Same content\n"})

    assert result1["ok"] is True
    assert result2["ok"] is True
    assert "无需写入" in result2["data"]

    count_before = len(_patches())
    await _handle_write_file({"path": str(test_file), "content": "Same content\n"})
    assert len(_patches()) == count_before


async def test_patch_directory_created(tmp_path):
    """补丁目录由一次真实写入触发自动创建 (测试环境里初始不存在)"""
    d = patch_dir()
    assert not d.exists(), "隔离失效: 补丁目录不应预先存在 (应落在 XIAOLEI_STATE_DIR 下)"
    await _handle_write_file({"path": str(tmp_path / "mkdir_probe.txt"), "content": "x\n"})
    assert d.exists() and d.is_dir()


# ── 2026-11-30 T4: write_file 覆盖路径的 .orig 回滚锚 + diff 回灌真换行 ──

def _find_patch_group_with_orig(tmp_file_content: str) -> "Path | None":
    """按 .orig 快照内容定位补丁组 (patch_dir 跨用例共享, 按内容找目标组)。"""
    d = patch_dir()
    if not d.is_dir():
        return None
    for p in sorted(d.glob("*.patch"), key=lambda x: x.stat().st_mtime, reverse=True):
        orig = Path(str(p)[: -len(".patch")] + ORIG_SUFFIX)
        if orig.exists() and orig.read_text(encoding="utf-8") == tmp_file_content:
            return p
    return None


async def test_write_file_overwrite_keeps_orig_snapshot(tmp_path):
    """覆盖已存在文件 → 同名 .orig 快照 = 改前内容 (/restore 回滚锚)。"""
    f = tmp_path / "overw.txt"
    old = "line one\nline two\nline three\n"
    f.write_text(old, encoding="utf-8")

    result = await _handle_write_file({
        "path": str(f),
        "content": "line one CHANGED\nline two\n",
    })
    assert result["ok"] is True

    group = _find_patch_group_with_orig(old)
    assert group is not None, "覆盖写必须落 .orig 改前快照 (回滚依据)"
    assert group.read_text(encoding="utf-8").startswith("--- ")


async def test_write_file_receipt_diff_reinjection_real_newline(tmp_path):
    """覆盖成功回执带「变更:」diff 摘要, 且是真换行不是字面 \\n (T4 根因)。

    旧 bug: `result_msg += f"\\n变更: ..."` 落的是字面反斜杠+n,
    模型看到的是一坨 `\\n变更:` 假换行 (2026-11-30 交接报告 T4)。
    """
    f = tmp_path / "diff_reinject.txt"
    old = "".join(f"old line {i}\n" for i in range(12))
    f.write_text(old, encoding="utf-8")

    result = await _handle_write_file({
        "path": str(f),
        "content": "".join(f"new line {i}\n" for i in range(6)),
    })
    assert result["ok"] is True
    data = str(result.get("data") or "")
    assert "变更:" in data, "覆盖回执必须回灌 diff 变更摘要"
    assert "\\n变更" not in data, "diff 摘要前不得出现字面反斜杠+n (旧 bug 复发)"
