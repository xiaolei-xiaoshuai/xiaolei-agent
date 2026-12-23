"""回归守卫: 「执行报告已打开」不许把路径换行挤到下一行 (2026-11-02 cli.py 实跑)。

## 现场 (`cli.py "/orchestrate 2 ..."` 收尾）

```
    ☝️  执行报告已打开: 
/var/folders/r3/9px5jmhs00sfk85sn9rmycqh0000gp/T/workflow-exec-report.html
```

`print_success()` 走 rich `Console`；输出重定向到文件（非 TTY）时 rich 宽度按 80 列
折行，在「执行报告已打开:」后面的空格处断开，路径被甩到下一行顶格，
用户得手动把两行拼起来。

## 修法

新增 `cli.colors.print_success_nowrap()`（`soft_wrap=True`），报告行改走它 ——
路径永远跟提示同一行。
"""

import sys
from io import StringIO
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from rich.console import Console  # noqa: E402

from cli import colors  # noqa: E402

_PATH = "/var/folders/r3/9px5jmhs00sfk85sn9rmycqh0000gp/T/workflow-exec-report.html"


def _render(call, width=80):
    buf = StringIO()
    console = Console(file=buf, width=width, force_terminal=False,
                      highlight=False, emoji=False)
    call(console)
    return [ln for ln in buf.getvalue().splitlines() if ln.strip()]


def test_old_print_success_wraps_path_to_next_line():
    """反面对照：旧的 print_success 就是这么把路径甩到下一行的。"""
    lines = _render(lambda c: c.print(f"  [green]☝️  执行报告已打开: {_PATH}[/green]"))
    assert len(lines) == 2, lines


def test_nowrap_keeps_path_on_one_line(monkeypatch):
    buf = StringIO()
    monkeypatch.setattr(
        colors, "_console",
        Console(file=buf, width=80, force_terminal=False, highlight=False),
    )
    colors.print_success_nowrap(f"☝️  执行报告已打开: {_PATH}")
    out = buf.getvalue()
    assert _PATH.split("/")[-1] in out
    assert len([ln for ln in out.splitlines() if ln.strip()]) == 1, out


def test_report_call_site_uses_nowrap():
    src = (REPO_ROOT / "cli/handlers/chat_handler.py").read_text(encoding="utf-8")
    assert "print_success_nowrap(" in src, "执行报告那行必须走不折行的打印"
    assert 'print_success(f"  ☝️  执行报告已打开' not in src
