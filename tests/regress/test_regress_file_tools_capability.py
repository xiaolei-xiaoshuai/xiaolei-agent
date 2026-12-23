"""回归守卫: 文件工具能力对齐 OpenCode/Claude Code (2026-12-21).

四项行为修复 (只改 core/multi_agent_v2/tools/tool_registry.py):
  1. search_files 的 timeout 虚承诺兑现: description 说"默认 60、最大 600",
     旧实现硬编码 `subprocess.run(..., timeout=10)`, schema 也没有 timeout 键。
  2. grep case_sensitive 开关: False 时给 grep 加 `-i`。
  3. read_file 正文每行带 `<1-based 行号>: <内容>` 前缀 (对齐 OpenCode view.go),
     元数据头 `行 X-Y/N` 保留兼容。
  4. read_file 拒绝分支附结构化 `metadata.error_kind`:
     binary_file / directory_offset / non_regular_file。

hermetic: 全部用 tmp_path, 不写生产目录; subprocess.run 用 monkeypatch 捕获, 不真跑 grep。
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr

pytestmark = pytest.mark.asyncio


class _FakeProc:
    """grep 无匹配 (rc=1) → handler 走 ok('未找到匹配内容'), 不触发真实 grep。"""

    returncode = 1
    stdout = ""
    stderr = ""


def _capture_grep(monkeypatch):
    """monkeypatch subprocess.run, 返回 (cmd, kwargs) 捕获列表。"""
    calls = []

    def _fake(cmd, **kwargs):
        calls.append((list(cmd), dict(kwargs)))
        return _FakeProc()

    monkeypatch.setattr(subprocess, "run", _fake)
    return calls


def _content_lines(data: str):
    """取 `📄 ... | 行 X-Y/N` 头之后的正文行 (跳过空行/进度/截断提示)。"""
    lines = data.split("\n")
    idx = next(i for i, ln in enumerate(lines) if ln.startswith("📄 "))
    out = []
    for ln in lines[idx + 1:]:
        if not ln or ln.startswith("📊") or ln.startswith("⚠️"):
            break
        out.append(ln)
    return out


# ════════════════════════════════════════════════════════════════════
# 1. timeout: 从 args 传入 + 钳制 [1,600] + 默认 60
# ════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "given,expected",
    [
        (7, 7),          # 正常透传
        (0, 1),          # 下界钳制
        (-5, 1),
        (9999, 600),     # 上界钳制
        ("abc", 60),     # 非法值落默认
        (None, 60),      # 未传走默认 60
    ],
)
async def test_grep_timeout_from_args_clamped(monkeypatch, tmp_path, given, expected):
    calls = _capture_grep(monkeypatch)
    args = {"pattern": "needle", "path": str(tmp_path)}
    if given is not None:
        args["timeout"] = given
    r = await tr._handle_grep_search(args)
    assert r.get("ok") is True, r
    assert len(calls) == 1, f"必须真跑一次 (被 monkeypatch 捕获): {calls}"
    assert calls[0][1]["timeout"] == expected, (
        f"timeout={given!r} 应钳到 {expected}, 实得 {calls[0][1].get('timeout')!r}"
    )


async def test_search_files_passes_timeout_through(monkeypatch, tmp_path):
    """search_files(content_pattern=...) 必须把 timeout 透传给底层 grep。"""
    calls = _capture_grep(monkeypatch)
    r = await tr._handle_search_files({
        "content_pattern": "needle", "path": str(tmp_path), "timeout": 123,
    })
    assert r.get("ok") is True, r
    assert calls and calls[0][1]["timeout"] == 123, f"timeout 未透传: {calls}"


# ════════════════════════════════════════════════════════════════════
# 2. case_sensitive: False → -i, True/默认 → 无 -i
# ════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "given,want_i",
    [
        (False, True),
        (True, False),
        (None, False),   # 默认区分大小写
    ],
)
async def test_grep_case_sensitive_toggles_i(monkeypatch, tmp_path, given, want_i):
    calls = _capture_grep(monkeypatch)
    args = {"pattern": "Needle", "path": str(tmp_path)}
    if given is not None:
        args["case_sensitive"] = given
    r = await tr._handle_grep_search(args)
    assert r.get("ok") is True, r
    cmd = calls[0][0]
    assert ("-i" in cmd) is want_i, f"case_sensitive={given!r}: cmd={cmd}"


async def test_search_files_passes_case_sensitive_through(monkeypatch, tmp_path):
    calls = _capture_grep(monkeypatch)
    r = await tr._handle_search_files({
        "content_pattern": "Needle", "path": str(tmp_path), "case_sensitive": False,
    })
    assert r.get("ok") is True, r
    assert "-i" in calls[0][0], f"case_sensitive=False 未透传: {calls[0][0]}"


# ════════════════════════════════════════════════════════════════════
# 3. read_file 正文每行 `<N>: ` 行号前缀
# ════════════════════════════════════════════════════════════════════


async def test_read_file_content_lines_have_line_number_prefix(tmp_path):
    f = tmp_path / "numbered.txt"
    f.write_text("alpha\nbeta\ngamma", encoding="utf-8")
    r = await tr._handle_read_file({
        "path": str(f), "_session_id": "cap-line-no", "offset": 1, "limit": 200,
    })
    assert r.get("ok") is True, r
    data = r["data"]
    # 元数据头保留 (兼容既有守卫)
    assert "行 1-3/3" in data, data
    body = _content_lines(data)
    assert body == ["1: alpha", "2: beta", "3: gamma"], f"行号前缀缺失/错位: {body!r}"


async def test_read_file_line_numbers_are_absolute_on_offset(tmp_path):
    """offset=3 时第一行前缀必须是 `3: `, 不是 `1: `。"""
    f = tmp_path / "offset_numbered.txt"
    f.write_text("\n".join(f"line{i}" for i in range(1, 8)), encoding="utf-8")
    r = await tr._handle_read_file({
        "path": str(f), "_session_id": "cap-offset-no", "offset": 3, "limit": 2,
    })
    assert r.get("ok") is True, r
    assert "行 3-4/7" in r["data"], r["data"]
    assert _content_lines(r["data"]) == ["3: line3", "4: line4"]


# ════════════════════════════════════════════════════════════════════
# 4. 拒绝分支的结构化 metadata.error_kind
# ════════════════════════════════════════════════════════════════════


async def test_binary_file_has_error_kind(tmp_path):
    f = tmp_path / "logo.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff\xfe\x80" * 40)
    r = await tr._handle_read_file({"path": str(f)})
    assert r.get("ok") is False, r
    assert r.get("metadata", {}).get("error_kind") == "binary_file", r
    # 原文本提示保留
    assert "二进制" in str(r.get("error", "")), r


async def test_offset_past_eof_has_error_kind(tmp_path):
    f = tmp_path / "small.txt"
    f.write_text("only one line", encoding="utf-8")
    r = await tr._handle_read_file({"path": str(f), "offset": 999})
    assert r.get("ok") is False, r
    assert r.get("metadata", {}).get("error_kind") == "directory_offset", r
    assert "超出" in str(r.get("error", "")), r
    md = r["metadata"]
    assert md.get("offset") == 999 and md.get("total_lines") == 1, md


async def test_fifo_has_error_kind(tmp_path):
    f = tmp_path / "live.pipe"
    os.mkfifo(str(f))
    try:
        r = await tr._handle_read_file({"path": str(f)})
        assert r.get("ok") is False, r
        assert r.get("metadata", {}).get("error_kind") == "non_regular_file", r
        assert "非常规文件" in str(r.get("error", "")), r
    finally:
        f.unlink(missing_ok=True)


# ════════════════════════════════════════════════════════════════════
# 5. ToolDefinition.parameters 暴露新键 (schema 兑现)
# ════════════════════════════════════════════════════════════════════


async def test_search_files_schema_has_timeout_and_case_sensitive():
    td = next(t for t in tr._SANDBOX_TOOL_DEFS if t.name == "search_files")
    props = td.parameters["properties"]
    assert props["timeout"]["type"] == "number", props.get("timeout")
    assert props["case_sensitive"]["type"] == "boolean", props.get("case_sensitive")
    assert props["case_sensitive"].get("default") is True, props.get("case_sensitive")
