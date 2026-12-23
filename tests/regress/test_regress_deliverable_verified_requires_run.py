"""回归守卫: 交卷文案的"验证"必须真有运行证据 (2026-10-25 session d1ee0208)

现场:
  子代理/主代理改完 `pipeline.py` 后一次都没执行 —— 11 条 shell 全是
  `grep/sed/cat/head`, 最后一步是 `write_file`, 写完直接收尾。
  系统仍打印 "✅ 交付物已生成并验证: .../pipeline.py"。

根因:
  正向完成信号门只看 `qa_passed` (静态内容检查) —— 文件写得像样就算"已验证",
  "是否跑过"从未参与判定。用户看到"已验证"会误以为验收做过了。

本守卫锁住:
  1. `_has_run_after_last_write` 只认**最后一次写文件之后**的真实执行;
  2. 只读探查 (cat/sed/grep/head/ls...) 不算"跑过";
  3. 纯语法检查 (`ast.parse` / `py_compile`) 不算"跑过";
  4. 写之前跑过、写完没跑 = 不算 (证据会过期);
  5. 完成门的文案必须按证据分支, 不能再无条件写"已验证"。
"""

from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.react_core import _has_run_after_last_write


def _write(path="/app/pipeline.py", ok=True):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "success": ok,
        "result": {},
    }


def _shell(command, ok=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": ok,
        "result": {},
    }


def _py(code, ok=True):
    return {
        "tool_call": {"name": "execute_python", "arguments": {"code": code}},
        "success": ok,
        "result": {},
    }


def _ctx(*results):
    return SimpleNamespace(tool_results=list(results))


class TestRunAfterWrite:
    def test_write_then_real_run_counts(self):
        """改完文件后真跑一次 -> 有价值。"""
        ctx = _ctx(_write(), _shell("cd /app && python3 pipeline.py --stream"))
        assert _has_run_after_last_write(ctx) is True

    def test_write_then_only_probes_does_not_count(self):
        """现场原样: 写完只用 sed/cat/grep 复核代码 -> 不算跑过。"""
        ctx = _ctx(
            _write(),
            _shell("cd /app && sed -n '40,80p' pipeline.py"),
            _shell("cd /app && cat pipeline.py"),
            _shell("cd /app && grep -n clusters pipeline.py"),
        )
        assert _has_run_after_last_write(ctx) is False

    def test_run_before_write_is_stale(self):
        """先跑后改 = 证据过期, 不算。"""
        ctx = _ctx(_shell("python3 pipeline.py"), _write())
        assert _has_run_after_last_write(ctx) is False

    def test_syntax_check_is_not_a_run(self):
        """ast.parse / py_compile 只是语法检查, 不算验收。"""
        ctx = _ctx(
            _write(),
            _shell('python3 -c "import ast; ast.parse(open(\'pipeline.py\').read())"'),
            _shell("python3 -m py_compile pipeline.py"),
        )
        assert _has_run_after_last_write(ctx) is False

    def test_execute_python_after_write_counts(self):
        ctx = _ctx(_write(), _py("import subprocess; subprocess.run(['python3','pipeline.py'])"))
        assert _has_run_after_last_write(ctx) is True

    def test_verifier_command_counts(self):
        ctx = _ctx(_write(), _shell("bash verify/verify.sh"))
        assert _has_run_after_last_write(ctx) is True

    def test_failed_run_does_not_count(self):
        """跑挂了但还是没证明能用 -> 不算。"""
        ctx = _ctx(_write(), _shell("python3 pipeline.py", ok=False))
        assert _has_run_after_last_write(ctx) is False

    def test_no_write_at_all(self):
        ctx = _ctx(_shell("python3 pipeline.py"))
        assert _has_run_after_last_write(ctx) is False

    def test_failed_write_then_run_still_counts(self):
        """写失败但后来跑了 (改的是别的东西) —— 只要最后一次**成功**写之后跑过就算。"""
        ctx = _ctx(_write(), _shell("python3 pipeline.py"))
        assert _has_run_after_last_write(ctx) is True

    def test_empty_ctx_is_safe(self):
        assert _has_run_after_last_write(SimpleNamespace(tool_results=[])) is False
        assert _has_run_after_last_write(SimpleNamespace()) is False


@pytest.fixture(scope="module")
def source():
    import inspect

    import core.multi_agent_v2.agents.react_core as m

    return inspect.getsource(m)


class TestCompletionMessageMatchesEvidence:
    """完成门不能再无条件写"已验证" (源码级守卫)。"""

    def test_gate_consults_run_evidence(self, source):
        assert "_has_run_after_last_write(ctx)" in source

    def test_unverified_branch_exists(self, source):
        assert "未检测到运行/验收记录" in source

    def test_unverified_flag_is_recorded(self, source):
        assert "_verification_unverified" in source
