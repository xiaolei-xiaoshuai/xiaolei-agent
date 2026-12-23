"""回归: 用 Python 3.9 跑 `python3 cli.py` 必须启动即拦, 不许给一串"内部错误"。

现场 (2026-10-26):
    用户 `python3 cli.py -c 继续` 反复出现 `✗ 写 pipeline-deep.md · 失败(无详情)`;
    会话 JSON 里的原始报错是
        `unsupported operand type(s) for |: 'type' and 'NoneType'`,
    启动时还有一句
        `加载提供商插件 bonsai 失败: unsupported operand type(s) for | ...`。

根因: `python3` 指向系统 Python 3.9.6, 而 `write_file` handler 第一件事 import 的
`omission_detector.py` 用了 PEP 604 注解 `def _normalize_placeholder(line: str) -> str | None`。
3.9 下这类注解在 def 时就会 TypeError（要 3.10+）。项目 pyproject 已声明
requires-python >=3.13。

修法: 入口加 `_require_min_python()` —— 版本不够就打印"用 .venv / python3.13"并
SystemExit(2)。不是权限问题, 也不是沙盒问题。
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_root_cli():
    spec = importlib.util.spec_from_file_location(
        "_xiaolei_cli_version_guard_test", ROOT / "cli.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_xiaolei_cli_version_guard_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestPythonVersionGuard:
    def test_guard_passes_on_current_interpreter(self):
        cli = _load_root_cli()
        assert cli._require_min_python() is None, "支持范围内必须静默放行"

    def test_guard_blocks_python39_with_actionable_message(self, monkeypatch, capsys):
        cli = _load_root_cli()
        monkeypatch.setattr(sys, "version_info", (3, 9, 6, "final", 0))
        try:
            cli._require_min_python()
        except SystemExit as e:
            assert e.code == 2, "版本不符应 exit 2, 便于脚本判断"
        else:
            raise AssertionError("3.9 必须拦下, 不能继续跑到一堆工具报错")
        err = capsys.readouterr().err
        assert "3.9.6" in err, "要说清当前版本"
        assert "3.10" in err, "要说清要求的下限"
        assert ".venv/bin/python" in err, "要给出可操作的解法"
        assert "内部错误" in err, "要关联到用户实际看到的现象"

    def test_guard_message_locates_the_real_cause(self):
        """提示里要能指向根因模块, 否则用户仍以为是权限/沙盒问题。"""
        src = (ROOT / "cli.py").read_text(encoding="utf-8")
        assert "_require_min_python" in src
        assert "X | None" in src or "PEP 604" in src
        assert "write_file" in src, "提示要点名用户实际踩到的工具"

    def test_main_calls_guard_before_any_work(self):
        """main() 的第一条**可执行**语句必须是版本自检 (docstring 不算)。"""
        import ast
        tree = ast.parse((ROOT / "cli.py").read_text(encoding="utf-8"))
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "main")
        stmts = [
            s for s in fn.body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
        ]
        first = stmts[0]
        assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Call), (
            f"main() 第一条语句不是调用: {ast.dump(first)[:80]}"
        )
        assert getattr(first.value.func, "id", "") == "_require_min_python", (
            "插件启动/建会话之前必须先拦版本"
        )

    def test_pep604_modules_are_the_documented_reason(self):
        """把根因钉在代码上: write_file 依赖的 omission_detector 确实用 3.10+ 语法。"""
        target = ROOT / "core/multi_agent_v2/tools/omission_detector.py"
        src = target.read_text(encoding="utf-8")
        assert " | None" in src, "若已改成 3.9 兼容写法, 请同步更新本守卫与版本策略"
