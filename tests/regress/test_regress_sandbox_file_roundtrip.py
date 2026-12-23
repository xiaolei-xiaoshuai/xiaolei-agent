"""回归守卫: execute_python 沙盒写文件 与 execute_shell/read_file 工作目录错位 (2026-10-17 baidu 热搜事故)

根因链 (2026-10-17 08:54-08:58 日志):
  1. execute_python(沙盒, cwd=/tmp/agent_sandbox) 写 baidu_search_v2.py
     → SandboxExecutor 自动导出到 ~/Desktop/baidu_search_v2.py
  2. 结果文案却教 LLM "请询问用户确认保存路径，然后使用 write_file 工具写入文件"
     → LLM 以为文件在"当前工作目录"里
  3. execute_shell `python3 baidu_search_v2.py`(沙盒) → No such file or directory
  4. read_file `baidu_search_v2.py`(相对真实 cwd=仓库根) → 路径不存在, 且无任何沙盒提示
     → LLM 继续盲猜 + 循环 `ls ~/.xiaolei/truncated/`

守卫面 (纯逻辑, 不起真沙盒子进程, hermetic):
  A. format_file_writes_detected: 必须给出可执行的推荐绝对路径 + 沙盒边界警示,
     不再教 LLM "询问用户 + write_file 重写"
  B. _handle_read_file 相对路径 not-found: 附 "可能只存在于 execute_python 沙盒导出目录" 提示;
     绝对路径 not-found 不加该提示 (避免噪音)
"""

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.tools.sandbox_executor import format_file_writes_detected
from core.multi_agent_v2.tools.tool_registry import _handle_read_file
from core.multi_agent_v2.tools.tool_result import from_handler

pytestmark = pytest.mark.asyncio


# ════════════════════════════════════════════════════════════════
# A. execute_python 结果文案: 可执行的绝对路径 + 沙盒边界警示
# ════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_format_msg_contains_recommended_absolute_path():
    """结果文案必须带上推荐路径本体 (LLM 才能照抄执行)"""
    rec = os.path.expanduser("~/Desktop/baidu_search_v2.py")
    msg = format_file_writes_detected(
        file_writes=[{"path_hint": "baidu_search_v2.py", "line": 12, "type": "open_write"}],
        recommended_path=rec,
    )
    assert rec in msg


@pytest.mark.asyncio
async def test_format_msg_warns_sandbox_relative_path_boundary():
    """必须显式说清 沙盒/外部工作目录 边界: 相对路径在外面找不到, 要用绝对路径"""
    rec = os.path.expanduser("~/Desktop/baidu_search_v2.py")
    msg = format_file_writes_detected(
        file_writes=[{"path_hint": "baidu_search_v2.py", "line": 12, "type": "open_write"}],
        recommended_path=rec,
    )
    assert "沙盒" in msg, "缺少沙盒边界警示"
    assert "绝对路径" in msg or "完整路径" in msg, "缺少『用绝对路径』指引"


@pytest.mark.asyncio
async def test_format_msg_no_misleading_write_file_rewrite_advice():
    """旧文案的误导句 (文件其实已自动导出, 不需要 LLM 再确认 + write_file 重写) 必须消失"""
    rec = os.path.expanduser("~/Desktop/baidu_search_v2.py")
    msg = format_file_writes_detected(
        file_writes=[{"path_hint": "baidu_search_v2.py", "line": 12, "type": "open_write"}],
        recommended_path=rec,
    )
    assert "请询问用户确认保存路径" not in msg


# ════════════════════════════════════════════════════════════════
# B. read_file 相对路径 not-found: 沙盒导出提示
# ════════════════════════════════════════════════════════════════

async def test_read_file_relative_not_found_gets_sandbox_hint(tmp_path, monkeypatch):
    """相对文件名 not-found → 提示『可能只存在于 execute_python 沙盒导出目录 ~/Desktop』"""
    monkeypatch.chdir(tmp_path)
    r = await _handle_read_file({"path": "baidu_search_v2.py"})
    text = from_handler(r)
    assert "路径不存在" in text
    assert "execute_python" in text, "缺少 execute_python 沙盒提示"
    assert "沙盒" in text
    assert "~/Desktop" in text, "提示必须给出可执行的导出目录"


async def test_read_file_absolute_not_found_no_sandbox_hint(tmp_path, monkeypatch):
    """绝对路径 not-found 不附沙盒提示 (绝对路径不走沙盒导出逻辑, 避免噪音)"""
    monkeypatch.chdir(tmp_path)
    r = await _handle_read_file({"path": str(tmp_path / "no_such_probe_xyz.py")})
    text = from_handler(r)
    assert "路径不存在" in text
    assert "execute_python" not in text


async def test_read_file_relative_dir_name_no_sandbox_hint(tmp_path, monkeypatch):
    """相对目录名 (无 . 扩展点) 不附沙盒提示 — 列目录不是文件导出问题"""
    monkeypatch.chdir(tmp_path)
    r = await _handle_read_file({"path": "some_missing_dir"})
    text = from_handler(r)
    assert "路径不存在" in text
    assert "execute_python" not in text
