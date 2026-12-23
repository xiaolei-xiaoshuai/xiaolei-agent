"""回归守卫: DAG 协作状态机动态演示页 DOM 端到端测试（2026-11-18）。

在 Node.js 中运行 DOM 模拟 E2E 测试，验证单文件 HTML 演示页
(/Users/Admin/Desktop/DAG协作状态机-动态演示v2.html) 的：

1. 同时包含 <script id="core"> 和 <script id="ui"> 两个脚本块
2. core / ui 脚本语法合法（node --check）
3. 状态机核心逻辑通过 28 步脚本化执行流，收敛到终态（tc=23, is_terminal=true）
4. HTML 中包含关键 DOM 元素 ID（phases / dag / tickets / arbs / queued / b-play 等）
5. DOM 交互：点击相位卡片、键盘 1/2/3 切区、点击 DAG 节点、播放/暂停
"""

import subprocess
from pathlib import Path

import pytest

_JS_TEST = Path(__file__).with_name("test_regress_dag_dom_e2e.js")
_HTML_PATH = Path("/Users/Admin/Desktop/DAG协作状态机-动态演示v2.html")


def test_dag_dom_e2e():
    """运行 Node.js DOM 模拟 E2E 测试，47 个断言全部通过。

    依赖桌面演示 HTML 文件；文件被移走时跳过（环境问题，非代码回归）。
    """
    if not _HTML_PATH.exists():
        pytest.skip(f"桌面演示 HTML 缺失: {_HTML_PATH}")
    result = subprocess.run(
        ["node", str(_JS_TEST)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, (
        f"DOM E2E test failed (exit {result.returncode}):\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
