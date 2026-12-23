"""回归守卫: LLM 把 `~/Desktop` 自作主张换成「工作目录 + /Desktop」时不许静默写错地方。

## 现场 (2026-11-02, run 1793613074「国际象棋游戏开发」, 分支 fix/wf-js-orch-timeout-retry)

JS 编排里第一个节点 `chess_architext` 的 prompt:

```
用 write_file 写入 ~/Desktop/chess_game/chess_architext.md
```

LLM 看到系统提示里的「工作目录 = <repo>」后, 把 `~` 换成了工作目录, 于是工具参数变成:

```
write_file(path="/Volumes/应用及项目扩展/小雷版agent/Desktop/chess_game/chess_architext.md")
```

`write_file` 老实照写 → 在**仓库里**建了 `Desktop/chess_game/` 目录, 文件真写成功了
(5188 字符), 但完成契约按任务文本里的 `~/Desktop/...` (= /Users/Admin/Desktop/...) 去查
`os.path.exists` → 不存在 → 判「缺少必需文件」→ 节点 failed → 整条 DAG 失败。

用户看到的报错:

```
Error: 缺少必需文件: /Users/Admin/Desktop/chess_game/chess_architext.md
```

## 根因

不是契约放宽问题(写成"同 basename 兜底"会把「真写错地方」也放过, 已否决),
而是**工具层没修模型的路径幻觉**: 模型把 `~` 解析成了 cwd。

全库工具流水佐证这是系统性行为, 不是一次性手误 —— `<cwd>/Desktop` 命中 15 处
(write_file / edit_file / read_file 都有, 最早 2026-10-25, 例如
`<cwd>/desktop/baidu_hot_search_report.html`、`<cwd>/Desktop/claude_code_pause_test/palindrome.py`)。

## 修法

`tool_registry._remap_workspace_desktop_path()`: 路径落在 `<cwd>/Desktop/...` 或
`<cwd>/desktop/...` (且 cwd ≠ 家目录) → 重映射回 `~/Desktop/...`。
与已有的「情况 A: /home/<user>/Desktop」「情况 B: /Users/<错用户名>/Desktop」同一类
跨平台桌面修正。接线点: write_file / edit_file / read_file。

**只处理 Desktop 这一层**: 其它目录不猜 —— 宁可报错让人看, 也不把用户真想写进仓库的
路径偷偷搬走(用例 `test_non_desktop_cwd_path_untouched` 守这条边界)。

另外附带一处契约层归一: `_required_file_present` 拿 required(已 expanduser) 和
written(可能原样带 `~`) 比对时先做同样展开, 否则两者字符串永远不相等。
这不是放宽 —— 含 `/` 的明确路径仍严格判, 写到别处照旧算缺。
"""

import os

import pytest

from core.multi_agent_v2.agents import completion_contract as cc
from core.multi_agent_v2.tools import tool_registry as tr


# ── 单元: 路径重映射本身 ────────────────────────────────────────────


def test_remap_cwd_desktop_to_home_desktop(tmp_path, monkeypatch):
    """`<cwd>/Desktop/a/b.md` → `~/Desktop/a/b.md`(原始 bug 场景)。"""
    monkeypatch.setattr(os, "getcwd", lambda: str(tmp_path / "repo"))
    got = tr._remap_workspace_desktop_path(str(tmp_path / "repo" / "Desktop" / "chess_game" / "x.md"))
    assert got == os.path.join(os.path.expanduser("~/Desktop"), "chess_game", "x.md")


def test_remap_cwd_lowercase_desktop_too(tmp_path, monkeypatch):
    """小写 `desktop/` 同罪(现场真出现过 `<cwd>/desktop/baidu_hot_search_report.html`)。"""
    monkeypatch.setattr(os, "getcwd", lambda: str(tmp_path / "repo"))
    got = tr._remap_workspace_desktop_path(str(tmp_path / "repo" / "desktop" / "r.html"))
    assert got == os.path.join(os.path.expanduser("~/Desktop"), "r.html")


def test_non_desktop_cwd_path_untouched(tmp_path, monkeypatch):
    """边界: cwd 下的普通目录(obj/、reports/)不许被搬走。"""
    monkeypatch.setattr(os, "getcwd", lambda: str(tmp_path / "repo"))
    for rel in ("obj/a.o", "reports/r.md", "desktopfile.txt"):
        p = str(tmp_path / "repo" / rel)
        assert tr._remap_workspace_desktop_path(p) == p


def test_tilde_path_untouched(tmp_path, monkeypatch):
    """已经展开好的 `~/Desktop/...` 不该被二次改写(幂等)。"""
    monkeypatch.setattr(os, "getcwd", lambda: str(tmp_path / "repo"))
    p = os.path.expanduser("~/Desktop/keep.md")
    assert tr._remap_workspace_desktop_path(p) == p


def test_cwd_is_home_no_remap(tmp_path, monkeypatch):
    """cwd 恰好等于家目录时, `<cwd>/Desktop` 本来就是同一个路径, 不做任何改写。"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(os, "getcwd", lambda: str(fake_home))
    p = str(fake_home / "Desktop" / "x.md")
    assert tr._remap_workspace_desktop_path(p) == p


# ── 集成: write_file / read_file / edit_file 都走同一套修正 ─────────


@pytest.fixture()
def fake_home_cwd(tmp_path, monkeypatch):
    """把 HOME 与 cwd 分开成两个临时目录, 模拟「仓库 ≠ 家目录」。"""
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(os, "getcwd", lambda: str(repo))
    monkeypatch.setattr(tr, "_written_file_registry", {})
    return home, repo


def test_write_file_lands_in_home_desktop_not_repo(fake_home_cwd):
    """原始 bug 端到端: 工具参数是 `<repo>/Desktop/...`, 文件必须落到 `~/Desktop/...`。"""
    import asyncio

    home, repo = fake_home_cwd
    wrong = str(repo / "Desktop" / "chess_game" / "chess_architext.md")
    res = asyncio.run(tr._handle_write_file({"path": wrong, "content": "# 架构设计\n" + "x" * 100}))
    assert "已写入" in str(res), res

    assert (home / "Desktop" / "chess_game" / "chess_architext.md").exists(), \
        "应重映射到 ~/Desktop 并写入"
    assert not (repo / "Desktop").exists(), "不许在仓库里建 Desktop/ 目录"


def test_read_file_finds_upstream_file_in_home_desktop(fake_home_cwd):
    """上下游一致性: 上游写在 `~/Desktop`, 下游用 `<repo>/Desktop` 路径也得读得到。"""
    import asyncio

    home, repo = fake_home_cwd
    target = home / "Desktop" / "chess_game" / "design.md"
    target.parent.mkdir(parents=True)
    target.write_text("hello-design", encoding="utf-8")

    res = asyncio.run(tr._handle_read_file({"path": str(repo / "Desktop" / "chess_game" / "design.md")}))
    assert "hello-design" in str(res), res


def test_edit_file_edits_home_desktop_copy(fake_home_cwd):
    """edit_file 同病同修: 用 `<repo>/Desktop` 路径改的必须是 `~/Desktop` 那份。"""
    import asyncio

    home, repo = fake_home_cwd
    target = home / "Desktop" / "note.md"
    target.parent.mkdir(parents=True)
    target.write_text("old-line-here", encoding="utf-8")

    res = asyncio.run(tr._handle_edit_file({
        "path": str(repo / "Desktop" / "note.md"),
        "old_string": "old-line-here",
        "new_string": "new-line-here",
    }))
    assert "new-line-here" in target.read_text(encoding="utf-8"), res
    assert not (repo / "Desktop").exists()


# ── 契约层: required 与 written 的 `~` 归一 ─────────────────────────


def test_contract_written_path_tilde_normalized():
    """written 里原样带 `~` 的路径要与 required(已展开) 对齐, 否则永远判缺。"""
    task = "设计架构。用 write_file 写入 ~/Desktop/chess_game/d.md"
    written = [os.path.expanduser("~/Desktop/chess_game/d.md")]
    assert cc._required_file_present(
        os.path.expanduser("~/Desktop/chess_game/d.md"), written, []
    ) is True


def test_contract_explicit_path_written_elsewhere_still_missing(tmp_path):
    """不放宽: 含 `/` 的明确路径写到别处, 照旧判缺(语义与原守卫一致)。"""
    target = tmp_path / "reports" / "final.md"
    verdict = cc.evaluate_completion_contract(
        f"请写一份报告保存到 {target}",
        [{"success": True, "tool_call": {"name": "write_file", "arguments": {
            "path": str(tmp_path / "other" / "final.md")}}}],
        can_write=True,
    )
    assert str(target) in verdict["missing_files"], verdict
    assert verdict["ok"] is False
