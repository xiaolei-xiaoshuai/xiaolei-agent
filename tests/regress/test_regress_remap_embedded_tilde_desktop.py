"""回归: `<cwd>/../~/Desktop/...` 这类「~ 拼在绝对路径后面」的幻觉没被既有重映射接住

## 现场 (run 1793803589, 2026-11-04 22:37:28)

`chess_ui` 节点的第一次 `read_file` 参数是：

```
/Volumes/应用及项目扩展/小雷版agent/../~/Desktop/chess_game/chess_architecture_design.md
```

既有 `_remap_workspace_desktop_path` 只认 `<cwd>/Desktop`（大小写两版），
这种「cwd + `/../` + 字面 `~`」不匹配 → 直接报

```
错误: 路径不存在: /Volumes/.../小雷版agent/../~/Desktop/chess_game/chess_architecture_design.md
```

白烧一轮工具调用；该节点随后反复 ls 三轮，最终 `completion_contract_unmet` 放弃。

## 修法

`_remap_workspace_desktop_path` 先做一次「内嵌家目录还原」：
路径里出现字面 `~` 段、且它后面紧跟 `Desktop`/`desktop`、前面只剩 cwd 段与若干 `..`
→ 整段重建为 `~/Desktop/...`，然后走既有逻辑。

**仍然只认 Desktop 这一层**（`<cwd>/../~/Documents/x` 不动），
`~/Desktop/a~b.md` 这种文件名里的波浪号不受影响。
"""
import os

import pytest

from core.multi_agent_v2.tools import tool_registry as tr


def _repo(tmp_path):
    return str(tmp_path / "repo")


def test_cwd_tilde_desktop_remapped(tmp_path, monkeypatch):
    """`<cwd>/~/Desktop/x.md` → `~/Desktop/x.md`。"""
    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    raw = os.path.join(_repo(tmp_path), "~", "Desktop", "chess_game", "x.md")
    got = tr._remap_workspace_desktop_path(raw)
    assert got == os.path.join(os.path.expanduser("~/Desktop"), "chess_game", "x.md")


def test_cwd_parent_tilde_desktop_remapped(tmp_path, monkeypatch):
    """`<cwd>/../~/Desktop/x.md` → `~/Desktop/x.md`（现场原样）。"""
    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    raw = os.path.join(_repo(tmp_path), "..", "~", "Desktop", "chess_game", "x.md")
    got = tr._remap_workspace_desktop_path(raw)
    assert got == os.path.join(os.path.expanduser("~/Desktop"), "chess_game", "x.md")


def test_cwd_two_levels_up_tilde_desktop_remapped(tmp_path, monkeypatch):
    """`<cwd>/../../~/Desktop/x.md` 同样还原。"""
    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    raw = os.path.join(_repo(tmp_path), "..", "..", "~", "Desktop", "x.md")
    got = tr._remap_workspace_desktop_path(raw)
    assert got == os.path.join(os.path.expanduser("~/Desktop"), "x.md")


def test_lowercase_desktop_after_tilde(tmp_path, monkeypatch):
    """小写 `desktop` 同样处理（现场出现过 `<cwd>/desktop/...`）。"""
    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    raw = os.path.join(_repo(tmp_path), "..", "~", "desktop", "r.html")
    got = tr._remap_workspace_desktop_path(raw)
    # 大小写保留原样: ~/desktop 在 macOS 上就是 ~/Desktop
    assert got.rstrip("/") .lower() == os.path.join(
        os.path.expanduser("~/Desktop"), "r.html").lower()


def test_non_desktop_after_tilde_untouched(tmp_path, monkeypatch):
    """边界: `~` 后面不是 Desktop 就不猜（宁可报错, 别把用户真想写的搬走）。"""
    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    for rel in ("Documents/x.md", "project/src/a.py", "Downloads/z.zip"):
        raw = os.path.join(_repo(tmp_path), "..", "~", rel)
        assert tr._remap_workspace_desktop_path(raw) == raw


def test_tilde_inside_filename_untouched(tmp_path, monkeypatch):
    """文件名里的波浪号（`a~b.md`）不是家目录段, 不许动。"""
    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    raw = os.path.join(os.path.expanduser("~/Desktop"), "a~b.md")
    assert tr._remap_workspace_desktop_path(raw) == raw


def test_plain_home_desktop_unchanged(tmp_path, monkeypatch):
    """正常 `~/Desktop/x.md` 原样返回（幂等）。"""
    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    raw = os.path.join(os.path.expanduser("~/Desktop"), "x.md")
    assert tr._remap_workspace_desktop_path(raw) == raw


def test_legacy_cwd_desktop_still_works(tmp_path, monkeypatch):
    """旧语义不能退化: `<cwd>/Desktop/x.md` 仍然还原。"""
    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    raw = os.path.join(_repo(tmp_path), "Desktop", "x.md")
    assert tr._remap_workspace_desktop_path(raw) == os.path.join(
        os.path.expanduser("~/Desktop"), "x.md")


def test_no_remap_when_cwd_is_home(monkeypatch):
    """cwd 就是家目录 → 本来就是同一路径, 不改写。"""
    home = os.path.expanduser("~")
    monkeypatch.setattr(os, "getcwd", lambda: home)
    raw = os.path.join(home, "Desktop", "x.md")
    assert tr._remap_workspace_desktop_path(raw) == raw


def test_read_file_uses_remap_for_embeded_tilde(tmp_path, monkeypatch):
    """端到端: read_file 拿到 `<cwd>/../~/Desktop` 也要能读到（上游工具层接线）。"""
    import asyncio

    monkeypatch.setattr(os, "getcwd", lambda: _repo(tmp_path))
    target = tmp_path / "home" / "Desktop"
    target.mkdir(parents=True)
    (target / "design.md").write_text("hello", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(os.path, "expanduser",
                        lambda p: p.replace("~", str(tmp_path / "home"), 1) if p.startswith("~") else p)

    raw = os.path.join(_repo(tmp_path), "..", "~", "Desktop", "design.md")
    res = asyncio.run(tr._handle_read_file({"path": raw}))
    assert res.get("ok") is True, res
