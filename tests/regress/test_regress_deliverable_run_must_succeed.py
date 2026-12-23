"""回归守卫: "跑过"必须是真跑绿 —— 完成门消费事实回执 (2026-11-09)

## 现场根因 (docs/analysis/00 假完成链)

`react_core._check_deliverable_verified` 只判「命令串里有没有出现交付物文件名」:

    if os.path.basename(_exp) in cmd:
        return True

于是 `python pipeline.py` 崩了 (退出码 2 / 抛异常) 也算"验证过" —— 完成门
照常打印「✅ 交付物已生成并验证」。同理 `_has_run_after_last_write` 只看
工具层 `success`，而本地 shell 返回非 0 时工具层仍是 success=True。

## 修法 (本次)

事实回执（`fact_receipt.py`）把退出码变成结构化事实，三个消费点改为:

- `_check_deliverable_verified`：回执说失败 → 这条运行不算验证；
- `_has_run_after_last_write`：回执说失败 → 不算"跑过"；
- `verify_claim._run_ok` / `verification_verdict` / `_selftest_runs`：同一口径。

**兼容**: 回执未知 (None) 时保持旧行为 —— 老快照 (-c 续接) 和手工构造的
tool_results 没有 `_fact`，不能因为缺字段就判红。

## 守卫面

1. 失败运行不再被当成交付物验证证据 (三个消费点);
2. 成功运行照旧放行 (防误杀);
3. 老数据 (无回执) 行为不变;
4. 硬失败文本仍压过退出码 0 (基准实跑 `can't open file` 场景);
5. 自测门: 带 __main__ 的交付物跑红 → selftest_failed, 不再算 pass。
"""
import os
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.react_core import (
    _check_deliverable_verified,
    _has_run_after_last_write,
)
from core.multi_agent_v2.agents.verify_claim import (
    _run_ok,
    selftest_issue,
    verification_verdict,
)


def _write(path, ok=True, content=""):
    return {
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": content}},
        "success": ok,
        "result": {"content": [{"text": "written"}]},
    }


def _run(command, ok=True, exit_code=None, code=None, text="", tool="execute_shell"):
    args = {"code": code} if tool == "execute_python" else {"command": command}
    r = {
        "tool_call": {"name": tool, "arguments": args},
        "success": ok,
        "result": {"content": [{"text": text}]},
    }
    if exit_code is not None:
        r["result"]["_fact"] = {
            "kind": "exec", "tool": tool, "exit": exit_code, "ok": ok,
        }
    return r


def _ctx(*results):
    return SimpleNamespace(tool_results=list(results), _written_files=[])


# ── 1. 交付物验证证据: 跑挂 ≠ 验证过 ──────────────────────────────────────

class TestDeliverableVerifiedRequiresPass:

    def test_failed_run_with_exit_code_is_not_verified(self):
        """核心修复: 文件名字出现在命令里, 但退出码 2 → 不算验证过。"""
        ctx = _ctx(_write("/app/pipeline.py"),
                   _run("python3 /app/pipeline.py", exit_code=2))
        assert _check_deliverable_verified(ctx, "/app/pipeline.py") is False

    def test_passing_run_is_verified(self):
        ctx = _ctx(_write("/app/pipeline.py"),
                   _run("python3 /app/pipeline.py", exit_code=0))
        assert _check_deliverable_verified(ctx, "/app/pipeline.py") is True

    def test_failed_tool_call_is_not_verified(self):
        """工具层 success=False 的运行, 旧实现也返回 True (同批修的邻接缺口)。"""
        ctx = _ctx(_write("/app/pipeline.py"),
                   _run("python3 /app/pipeline.py", ok=False))
        assert _check_deliverable_verified(ctx, "/app/pipeline.py") is False

    def test_legacy_run_without_receipt_still_counts(self):
        """老快照/手工构造的 tool_results 没有 _fact —— 行为必须不变。"""
        ctx = _ctx(_write("/app/a.py"), _run("python3 /app/a.py"))
        assert _check_deliverable_verified(ctx, "/app/a.py") is True

    def test_readback_still_counts(self):
        ctx = _ctx(_write("/app/a.md"), {
            "tool_call": {"name": "read_file", "arguments": {"path": "/app/a.md"}},
            "success": True,
            "result": {"content": [{"text": "content"}]},
        })
        assert _check_deliverable_verified(ctx, "/app/a.md") is True

    def test_unrelated_run_does_not_count(self):
        ctx = _ctx(_write("/app/a.py"),
                   _run("python3 /app/b.py", exit_code=0))
        assert _check_deliverable_verified(ctx, "/app/a.py") is False


# ── 2. "跑过"证据: 回执失败 → 不算 ─────────────────────────────────────────

class TestRunAfterLastWriteRequiresPass:

    def test_failed_exit_after_write_does_not_count(self):
        ctx = _ctx(_write("/app/a.py"),
                   _run("python3 /app/a.py", exit_code=1))
        assert _has_run_after_last_write(ctx) is False

    def test_passing_exit_after_write_counts(self):
        ctx = _ctx(_write("/app/a.py"),
                   _run("python3 /app/a.py", exit_code=0))
        assert _has_run_after_last_write(ctx) is True

    def test_legacy_entries_unchanged(self):
        ctx = _ctx(_write("/app/a.py"), _run("python3 /app/a.py"))
        assert _has_run_after_last_write(ctx) is True


# ── 3. verify_claim 同口径 ────────────────────────────────────────────────

class TestVerifyClaimConsumesReceipt:

    def test_run_ok_false_on_nonzero_exit(self):
        """工具层 success=True + 输出干净, 但退出码 1 → 不是"跑绿"。"""
        assert _run_ok(_run("python3 x.py", exit_code=1, text="hello")) is False

    def test_run_ok_true_on_zero_exit(self):
        assert _run_ok(_run("python3 x.py", exit_code=0, text="hello")) is True

    def test_run_ok_legacy_without_receipt(self):
        assert _run_ok(_run("python3 x.py", text="hello")) is True

    def test_verification_verdict_reads_exit_from_receipt(self):
        verdict, evidence = verification_verdict(
            _run("pytest -q", exit_code=2, text="collecting ..."))
        assert verdict == "fail", (verdict, evidence)

    def test_verification_verdict_success(self):
        verdict, _ = verification_verdict(
            _run("pytest -q", exit_code=0, text="10 passed in 1.2s"))
        assert verdict == "pass"

    def test_hard_failure_text_still_beats_zero_exit(self):
        """基准现场: 外层命令退出 0, 验证器自己 can't open file 崩了 → 必须判红。"""
        verdict, evidence = verification_verdict(
            _run("bash verify.sh; echo done", exit_code=0,
                 text="python3: can't open file '/app/pipeline.py'"))
        assert verdict == "fail"
        assert "can't open file" in evidence

    def test_legacy_text_exit_code_still_works(self):
        verdict, _ = verification_verdict(_run("pytest -q", text="退出码 5"))
        assert verdict == "fail"


# ── 4. 自测门: 带 __main__ 的交付物跑红 → selftest_failed ─────────────────

@pytest.mark.parametrize("exit_code,expected_kind", [
    (1, "selftest_failed"),
    (0, None),
])
def test_selftest_gate_uses_exit_code(tmp_path, exit_code, expected_kind):
    script = tmp_path / "calc.py"
    script.write_text(
        "def add(a, b):\n    return a + b\n\n"
        "if __name__ == '__main__':\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    ctx = SimpleNamespace(
        task_description="写一个 calc.py，包含 __main__ 自测入口",
        tool_results=[
            _write(str(script), content=script.read_text(encoding="utf-8")),
            # 输出文本干净 —— 全靠退出码判红 (旧实现会当 pass)
            _run(f"python3 {script}", exit_code=exit_code, text="ok"),
        ],
    )
    issue = selftest_issue(ctx)
    if expected_kind is None:
        assert issue is None, issue
    else:
        assert issue and issue["kind"] == expected_kind, issue
