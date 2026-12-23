"""test_regress_self_written_cli_argparse_hint.py

Fix #4 (session 0fa9f012 根因 #4): 会话中 self-written .py 的 argparse 失败 → 注入 --help 提示。

场景：会话里自己 write_file 写了一个 .py 脚本，后续 execute_shell 跑该脚本时 argparse 报
"unrecognized arguments" / 缺少必填参数，模型容易一直猜参数名导致连续失败。
修法：命中（argparse 失败文本 + python <xxx.py> 目标 + 该脚本在本会话
_written_file_registry 中）时，在结果文本里追加“先 --help 核对参数名”的提示。

三条门缺一不可：
  1. 输出文本是 argparse 失败（usage: ... error: ...）；
  2. 命令行里确实是 `python[3] <xxx.py>` 调用；
  3. 该脚本名在本会话 _written_file_registry 桶里（key 形 "<sid>|<path>"）。
"""

import pytest


class _FakeCtx:
    def __init__(self, sid="sess-hint"):
        self.session_id = sid


@pytest.fixture
def reg():
    """返回 (sid, registry) 并保证每个用例干净。"""
    import core.multi_agent_v2.tools.tool_registry as tr

    sid = "sess-hint"
    tr._written_file_registry.clear()
    yield sid, tr._written_file_registry
    tr._written_file_registry.clear()


def _reg_file(reg, sid, path):
    """按生产口径把文件登记进会话桶：key = f"{sid}|{path}"。"""
    reg[f"{sid}|{path}"] = {"path": path}


def _hint(command, text, ctx):
    from core.multi_agent_v2.tools.tool_registry import _self_written_cli_argparse_hint

    return _self_written_cli_argparse_hint(command, text, ctx)


def test_non_argparse_failure_returns_none(reg):
    sid, reg = reg
    _reg_file(reg, sid, "foo.py")
    ctx = _FakeCtx(sid)
    # 正常执行输出，不是 argparse 失败 → 不干预
    assert _hint("python3 foo.py --mode x", "ok: 2 rows written", ctx) is None


def test_argparse_failure_no_python_py_target_returns_none(reg):
    sid, reg = reg
    _reg_file(reg, sid, "foo.py")
    ctx = _FakeCtx(sid)
    text = "usage: cli.py [-h] --mode MODE\ncli.py: error: unrecognized arguments: --bogus"
    # 没有 `python xxx.py` 调用形态 → 不提取 .py 目标 → None
    assert _hint("cli.py --bogus", text, ctx) is None


def test_py_not_in_session_registry_returns_none(reg):
    sid, reg = reg
    _reg_file(reg, sid, "foo.py")
    ctx = _FakeCtx(sid)
    text = "usage: bar.py [-h]\nbar.py: error: the following arguments are required: --input"
    # bar.py 不在本会话 registry 桶里 → 不干预（可能是系统自带脚本）
    assert _hint("python3 bar.py", text, ctx) is None


def test_full_match_returns_hint_with_help(reg):
    sid, reg = reg
    _reg_file(reg, sid, "sort_data.py")
    ctx = _FakeCtx(sid)
    text = (
        "usage: sort_data.py [-h] --infile INFILE\n"
        "sort_data.py: error: unrecognized arguments: --input data.csv"
    )
    out = _hint("python3 sort_data.py --input data.csv", text, ctx)
    assert out is not None
    assert "--help" in out
    assert "sort_data.py" in out
    assert "本会话自己 write_file" in out


def test_hint_uses_basename_not_full_path(reg):
    sid, reg = reg
    _reg_file(reg, sid, "deep/nested/script.py")
    ctx = _FakeCtx(sid)
    text = "usage: script.py [-h]\nscript.py: error: arguments are required"
    out = _hint("python3 deep/nested/script.py", text, ctx)
    assert out is not None
    assert "script.py" in out
    # 提示里不该泄漏完整嵌套路径作为“脚本名”
    assert "deep/nested" not in out.split("💡")[-1]


def test_empty_or_none_text_returns_none(reg):
    sid, reg = reg
    _reg_file(reg, sid, "a.py")
    ctx = _FakeCtx(sid)
    assert _hint("python3 a.py", "", ctx) is None
    assert _hint("python3 a.py", None, ctx) is None


def test_registry_is_per_session_isolated(reg):
    """sid 不同的桶互不干扰：sess-A 写过的脚本不在 sess-B 桶里，不提示。"""
    import core.multi_agent_v2.tools.tool_registry as tr

    tr._written_file_registry.clear()
    tr._written_file_registry[f"sess-A|gen.py"] = {"path": "gen.py"}
    ctx_b = _FakeCtx("sess-B")
    text = "usage: gen.py [-h]\ngen.py: error: unrecognized arguments: --x"
    assert _hint("python3 gen.py", text, ctx_b) is None
    tr._written_file_registry.clear()
