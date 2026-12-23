"""回归守卫: write_file 同路径去重 = 内容指纹「进展」锚定 (OpenCode 哲学), 非数次数。

背景 (2026-10-19 事实锚定重构, 承接 shell 探查去重同方向):
  `_written_file_registry` 旧实现是纯次数锚定 — 只要内容在变就 count+1, 到 10 就拦。
  但"内容在变"恰恰是**有进展**, 这会把合法迭代改报告 (每次内容不同) 也拦掉, 等于
  百度热搜事故只从中间件搬到工具层。另有 stale bug: `prev["content"]` 只在首次建档
  写入, `if prev` 分支从不更新 → 之后比较永远拿第一次的内容。

新口径 (core/multi_agent_v2/tools/tool_registry.py 写去重段):
  - 每路径记录 `last_content` + 最近 12 个内容指纹 `history` + 无进展计数 `no_progress`;
  - 与最近一次写入**完全相同** → 短路 `✅ 文件内容相同，无需写入: {path}` (契约字面量);
  - 内容指纹是**没写过的新内容** → 有进展 → `no_progress` 清零 + 记指纹;
  - 内容指纹**已在历史里** (反复写回旧内容/振荡) → 无进展 → `no_progress += 1`;
    `no_progress >= 10` → 拦截 ("反复写入被拦截")。

守卫断言 (hermetic, tmp_path; 不碰生产目录/无外网):
  1. 同路径连写 12 次**全新内容** → 每次都不被拦 (有进展);
  2. 同路径反复写**同一批**旧内容振荡 (A,B,A,B,...) → 达阈值被拦;
  3. 第二次写**完全相同**内容 → 返回 "文件内容相同，无需写入";
  4. 异会话互相独立;
  5. 中途出现一次全新内容 → 无进展 streak 清零。
"""

import asyncio
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.tools import tool_registry as tr
from core.multi_agent_v2.tools.tool_registry import (
    _handle_write_file,
    _written_file_registry,
)


class _Ctx:
    def __init__(self, sid):
        self.session_id = sid


@pytest.fixture(autouse=True)
def _clear_registry():
    _written_file_registry.clear()
    yield
    _written_file_registry.clear()


def _write(path, content, ctx=None):
    args = {"path": str(path), "content": content}
    if ctx is not None:
        return asyncio.run(_handle_write_file(args, ctx=ctx))
    return asyncio.run(_handle_write_file(args))


# ── 1: 全新内容 (有进展) 永不因重复被拦 ──────────────────────────────────────
def test_12_distinct_new_contents_never_blocked(tmp_path):
    p = tmp_path / "report.html"
    for i in range(12):
        r = _write(p, f"<html><body>version {i}</body></html>")
        assert r.get("ok") is True, f"全新内容 (有进展) 第 {i + 1} 次不得被拦: {r}"


# ── 2: 反复写回旧内容 (振荡/无进展) 达阈值被拦 ───────────────────────────────
def test_oscillating_old_contents_blocked(tmp_path):
    p = tmp_path / "loop.html"
    assert _write(p, "content A").get("ok") is True, "第 1 个新内容 (有进展) 应放行"
    assert _write(p, "content B").get("ok") is True, "第 2 个新内容 (有进展) 应放行"
    last = None
    for i in range(12):
        last = _write(p, "content A" if i % 2 == 0 else "content B")
        if last.get("ok") is False:
            break
    assert last.get("ok") is False, "反复写回已写过的旧内容 (无进展) 达到阈值必须被拦"
    assert "反复写入" in str(last.get("error", "")), f"错误须含'反复写入': {last}"


# ── 3: 与最近一次写入完全相同 → 短路 (契约字面量) ────────────────────────────
def test_second_identical_content_short_circuits(tmp_path):
    p = tmp_path / "same.txt"
    r1 = _write(p, "same content")
    assert r1.get("ok") is True
    r2 = _write(p, "same content")
    assert r2.get("ok") is True, "相同内容应返回 ok (短路)"
    assert "文件内容相同，无需写入" in r2.get("data", ""), (
        f"相同内容短路占位必须逐字含契约句: {r2}")


# ── 4: 异会话互相独立 ────────────────────────────────────────────────────────
def test_sessions_independent(tmp_path):
    p = tmp_path / "shared.txt"
    _write(p, "A1", ctx=_Ctx("sA"))
    _write(p, "A2", ctx=_Ctx("sA"))
    rb_a = None
    for i in range(12):
        rb_a = _write(p, "A1" if i % 2 == 0 else "A2", ctx=_Ctx("sA"))
        if rb_a.get("ok") is False:
            break
    assert rb_a.get("ok") is False, "会话 A 反复写回旧内容应被拦 (前置条件)"
    # 会话 B 第一次写同一路径 → 放行 (桶隔离)
    rb = _write(p, "B1", ctx=_Ctx("sB"))
    assert rb.get("ok") is True, "异会话不得携带他会话的无进展计数"


# ── 5: 中途出现全新内容 → 无进展 streak 清零 ────────────────────────────────
def test_progress_resets_no_progress_streak(tmp_path):
    p = tmp_path / "reset.txt"
    _write(p, "A")
    _write(p, "B")
    # 9 次无进展 (未达阈值 10) → 都不得拦
    for i in range(9):
        r = _write(p, "A" if i % 2 == 0 else "B")
        assert r.get("ok") is True, f"第 {i + 1} 次无进展 (未达阈值) 不得拦: {r}"
    # 一次全新内容 → 有进展, streak 清零
    assert _write(p, "C-fresh").get("ok") is True
    # 再振荡 9 次: streak 从 0 重新计, 仍不该拦
    for i in range(9):
        r = _write(p, "A" if i % 2 == 0 else "B")
        assert r.get("ok") is True, f"进展清零后第 {i + 1} 次无进展不得拦: {r}"
