"""回归守卫: 权限弹窗 diff 逐行着色 (2026-11-10 对齐 OpenCode 权限弹窗的
diff.FormatDiff 视觉口径)

背景: C7 起权限弹窗 preview 折叠成 "+N/-M 行" 一行摘要; 本轮对齐 OpenCode —
diff 正文有界保留 (≤10 行, 见 test_regress_0007_perm_popup_collapse.py 的
迁移) 并在渲染层逐行着色: 增行绿 / 删行红 / hunk·文件头与摘要行 dim。
着色是纯内存行文本变换 (渲染路径红线: 弹窗内不读文件/不跑子进程)。

守卫策略: _style_diff_line 是纯函数直接导入验证; confirm_permission 的
kind 分支走静态源码断言 (无 TTY 依赖, 同 0007 口径)。
"""
import inspect
import re


def _style():
    from cli import popups
    return popups._style_diff_line


def test_added_line_green():
    """新增行 (+ 开头, 非 +++ 头) → green 标记"""
    st = _style()
    assert st("+    return 2") == "[green]+    return 2[/green]"


def test_deleted_line_red():
    """删除行 (- 开头, 非 --- 头) → red 标记"""
    st = _style()
    assert st("-    return 1") == "[red]-    return 1[/red]"


def test_hunk_and_file_headers_dim():
    """@@ hunk 头 / --- / +++ 文件头 → dim (不是增删内容)"""
    st = _style()
    assert st("@@ -1,3 +1,3 @@") == "[dim]@@ -1,3 +1,3 @@[/dim]"
    assert st("--- a/main.py") == "[dim]--- a/main.py[/dim]"
    assert st("+++ b/main.py") == "[dim]+++ b/main.py[/dim]"


def test_summary_line_dim():
    """"+N/-M 行 (path)" 统计摘要行 → dim, 不冒充增行"""
    st = _style()
    assert st("+2/-1 行  (b/main.py)") == "[dim]+2/-1 行  (b/main.py)[/dim]"


def test_truncation_marker_dim():
    """「… (另有 N 行)」截断标记 → dim"""
    st = _style()
    assert "…" in st("… (另有 23 行)")
    assert st("… (另有 23 行)") == "[dim]… (另有 23 行)[/dim]"


def test_context_line_plain():
    """上下文行 (空格开头) 原样返回, 不加任何 markup"""
    st = _style()
    ln = "  def foo():"
    assert st(ln) == ln


def test_plain_text_untouched():
    """普通文本行 (非 diff 形态) 原样返回 — 防止误着色"""
    st = _style()
    assert st("just some text") == "just some text"


def test_confirm_permission_diff_branch():
    """confirm_permission 应只对 kind=='diff' 走逐行着色, 其它保持整段 cyan
    (静态断言: 着色分支存在且受 kind 门控)"""
    import cli.popups
    src = inspect.getsource(cli.popups.confirm_permission)
    assert re.search(r'_kind\s*==\s*"diff"', src), \
        "confirm_permission 应有 diff kind 门控"
    assert "_style_diff_line" in src, "diff 分支应调 _style_diff_line 逐行着色"


def test_non_diff_kinds_keep_cyan():
    """非 diff kind 保持旧行为 (整段 cyan), 语义不被本轮改动波及"""
    import cli.popups
    src = inspect.getsource(cli.popups.confirm_permission)
    assert "[cyan]{ln}[/cyan]" in src, "非 diff 预览应保持 cyan 整段渲染"


def test_style_diff_line_no_io():
    """着色红线: 纯行文本变换 — 源码不出现 open/subprocess/import os.path 读盘
    (渲染路径只读快照, 对齐底栏 chrome 红线)"""
    import cli.popups
    src = inspect.getsource(cli.popups._style_diff_line)
    for token in ("open(", "subprocess", "Path(", "read_text"):
        assert token not in src, f"_style_diff_line 不得出现 {token!r} (渲染路径红线)"
