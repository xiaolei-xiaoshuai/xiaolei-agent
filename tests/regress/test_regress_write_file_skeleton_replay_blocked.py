"""回归守卫: HTML 骨架重放被拦（2026-10-30 实跑根因 —— 145s 白烧的那次）。

现场（d661c4fa959b，百度热搜任务）:
  17:57:43  LLM② → write_file 骨架 → ❌ `报告 section 未填充 (1 个空): 榜单`
  17:59:08  LLM③ → write_file **几乎相同**的骨架（2863 vs 2864 字符，
            只差一个 tool_call id）→ ❌ 同样的错误
  18:00:08  LLM④ → write_file 完整内容 → ✅

代价: LLM② + LLM③ 合计 47 + 85 = **132s**（占 300s 预算的 44%），
两个 sub-agent 会话总计白烧 145s。若第二次不重放，全程 158s 即可完成，
根本不会触发 300s 硬超时。

为什么现有两道门都没拦住:
  1. `prev.get("last_content") == content` —— 内容**不完全相同**（差 1 字符），不命中；
  2. 内容指纹不在 history 里 → 被判成「有进展」→ `no_progress` 清零。
  → 微小改动的骨架重放 = 通道全开。

修法（**不放宽 section 门** —— 它是防「骨架当交付」的假完成闸）:
  在 `_written_file_registry` 桶上记 `section_gate_fails` 连续失败次数；
  第 2 次起，错误信息**升级**为强制指令：禁止再 write_file，必须 edit_file。
  （宽容 1 次: 模型偶尔真是笔误；连续 2 次就是重放。）

守卫 (TDD 先红后绿):
  1. 第 1 次写骨架 → 拒绝（既有行为，零回归）。
  2. 第 2 次写「微改」骨架（加一个换行）→ 拒绝 + 错误信息含 edit_file 强制指令。
  3. 第 2 次的错误信息点明「已连续 N 次」，让模型看见自己的重放。
  4. 门本身没放宽: 空骨架仍然被拒（不是"放行骨架"）。
  5. 填好内容后正常通过（零回归）。
"""
from __future__ import annotations

import pytest

SKELETON = """<!DOCTYPE html>
<html><head><title>报告</title></head>
<body>
<h1>百度热搜</h1>
<!-- SECTION: 榜单 -->
<!-- SECTION: 分析 -->
</body></html>"""

FILLED = """<!DOCTYPE html>
<html><head><title>报告</title></head>
<body>
<h1>百度热搜</h1>
<!-- SECTION: 榜单 -->
<table><tr><td>党的二十届五中全会</td><td>790万</td></tr></table>
<!-- SECTION: 分析 -->
<div class="cat">时政类居前，民生类实用占比不低。</div>
</body></html>"""


@pytest.fixture(autouse=True)
def _clean_registry():
    """写去重桶是模块级全局 —— 用例间必须清，否则串场。"""
    from core.multi_agent_v2.tools import tool_registry as tr

    tr._written_file_registry.clear()
    yield
    tr._written_file_registry.clear()


def _run(coro):
    import asyncio
    return asyncio.run(coro)


class TestSkeletonReplayBlocked:
    def test_first_skeleton_rejected(self, tmp_path):
        """第 1 次写骨架 → 拒绝（既有行为零回归）。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        p = tmp_path / "report.html"
        r = _run(_handle_write_file({"path": str(p), "content": SKELETON}))
        assert r["ok"] is False, f"空骨架必须被拒: {r}"
        assert "section 未填充" in r["error"]

    def test_second_replay_gets_escalated_error(self, tmp_path):
        """第 2 次「微改」骨架 → 拒绝 + 强制 edit_file 指令。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        p = tmp_path / "report.html"
        r1 = _run(_handle_write_file({"path": str(p), "content": SKELETON}))
        assert r1["ok"] is False

        # 现场形状: 2863 → 2864 字符，只差一个字符
        replay = SKELETON + "\n"
        r2 = _run(_handle_write_file({"path": str(p), "content": replay}))
        assert r2["ok"] is False, f"骨架重放必须被拒: {r2}"
        err = r2["error"]
        assert "edit_file" in err, f"升级指令必须点名 edit_file: {err!r}"
        assert "连续" in err, f"应告知已连续 N 次: {err!r}"

    def test_replay_error_names_the_section(self, tmp_path):
        """错误信息要点名具体 section，模型才知道填哪。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        p = tmp_path / "report.html"
        _run(_handle_write_file({"path": str(p), "content": SKELETON}))
        r2 = _run(_handle_write_file({"path": str(p), "content": SKELETON + "\n"}))
        assert "榜单" in r2["error"] or "分析" in r2["error"], (
            f"应点名空 section: {r2['error']!r}"
        )

    def test_gate_not_loosened_filled_content_passes(self, tmp_path):
        """门没放宽: 填好内容正常通过（零回归）。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        p = tmp_path / "report.html"
        r = _run(_handle_write_file({"path": str(p), "content": FILLED}))
        assert r["ok"] is True, f"填好的报告不该被拒: {r}"

    def test_fail_counter_resets_after_success(self, tmp_path):
        """失败计数在成功写入后清零，不影响后续正常任务。"""
        from core.multi_agent_v2.tools import tool_registry as tr

        p = tmp_path / "report.html"
        _run(tr._handle_write_file({"path": str(p), "content": SKELETON}))
        _run(tr._handle_write_file({"path": str(p), "content": SKELETON + "\n"}))
        r_ok = _run(tr._handle_write_file({"path": str(p), "content": FILLED}))
        assert r_ok["ok"] is True
        # 成功后再写另一个骨架 → 计次从 1 重新开始（不是 3）
        p2 = tmp_path / "report2.html"
        r_new = _run(tr._handle_write_file({"path": str(p2), "content": SKELETON}))
        assert r_new["ok"] is False
        assert "连续" not in r_new["error"], (
            f"新文件的第 1 次失败不该带「连续」升级文案: {r_new['error']!r}"
        )


class TestOnlyHtmlAffected:
    def test_markdown_skeleton_not_gated(self, tmp_path):
        """section 门只对 .html/.htm —— .md 不受影响（零回归）。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        p = tmp_path / "notes.md"
        r = _run(_handle_write_file({"path": str(p), "content": "# 标题\n<!-- SECTION: X -->\n"}))
        assert r["ok"] is True, f".md 不该被 HTML section 门拦: {r}"


class TestRetryDoesNotInflateCount:
    """计次口径 = **不同的失败内容**，不是门的调用次数（2026-10-30 CLI 实跑暴露）。

    现场（cli.py 实跑 e2e_replay2）: agent 只写了 2 次骨架，错误信息却写
    「已连续 4 次」和「已连续 8 次」。根因: `tool_executor.py:388` 对 write_file
    **任何错误都自动重试**（最多 4 次，同一份内容），而计数器按门的调用次数累加
    → 一次 agent 尝试 = 4 次计次 → **第 2 次尝试就被判成"重放"**，升级指令提前
    误伤"模型真的在改内容"的正常迭代。
    """

    def test_same_content_retry_stays_at_one(self, tmp_path):
        """同一份骨架连写 3 次（模拟 executor 自动重试）→ 仍算第 1 次，不升级。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        p = tmp_path / "retry.html"
        for i in range(3):
            r = _run(_handle_write_file({"path": str(p), "content": SKELETON}))
            assert r["ok"] is False
            assert "连续" not in r["error"], (
                f"第 {i + 1} 次同内容（内部重试）不该升级: {r['error']!r}"
            )

    def test_distinct_content_then_escalates_with_two(self, tmp_path):
        """同内容重试 4 次 + 1 次微改 → 才升到第 2 次（数字必须是 2，不是 5）。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        p = tmp_path / "retry2.html"
        for _ in range(4):
            _run(_handle_write_file({"path": str(p), "content": SKELETON}))
        r = _run(_handle_write_file({"path": str(p), "content": SKELETON + "\n"}))
        assert r["ok"] is False
        assert "连续 2 次" in r["error"], (
            f"真重放应升到「连续 2 次」（内部重试不计次）: {r['error']!r}"
        )
        assert "连续 5 次" not in r["error"]

    def test_success_clears_both_counter_and_fingerprint(self, tmp_path):
        """成功写入后计数与指纹都清零 —— 换新内容重新从 1 开始。"""
        from core.multi_agent_v2.tools import tool_registry as tr

        p = tmp_path / "retry3.html"
        _run(tr._handle_write_file({"path": str(p), "content": SKELETON}))
        _run(tr._handle_write_file({"path": str(p), "content": SKELETON + "\n"}))
        assert _run(tr._handle_write_file({"path": str(p), "content": FILLED}))["ok"] is True

        key = tr._dedup_key(str(p))
        bucket = tr._written_file_registry.get(key) or {}
        assert bucket.get("section_gate_fails", 0) == 0
        assert bucket.get("section_fail_fp") is None

    def test_executor_retry_config_is_the_reason(self):
        """锁住前提: write_file 确实在 RETRYABLE_TOOLS 里且会被自动重试。

        这条测试的作用是"报警线" —— 哪天 executor 不再自动重试 write_file，
        本条守卫会提醒可以简化计次口径（而不是静默失效）。
        """
        from core.multi_agent_v2.agents.tool_executor import RETRYABLE_TOOLS
        from core.multi_agent_v2.tools import tool_registry as tr

        assert "write_file" in RETRYABLE_TOOLS, (
            "write_file 不再自动重试 → 计次口径可按尝试次数简化"
        )
        src = tr._section_gate_escalated.__doc__ or ""
        assert "content_fingerprint" in src or "内容指纹" in src, (
            "_section_gate_escalated 的 docstring 未记录「按内容指纹计次」的口径"
        )
