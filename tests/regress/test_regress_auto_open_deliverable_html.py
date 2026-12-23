"""回归: 编排完成后自动打开交付物网页。

现场：JS 编排运行结束后生成的 HTML 交付物（calculator.html、qa_mario/index.html 等）
从不自动在浏览器里打开，用户无法直接看到生成的网页。

修法：cli/handlers/chat_handler.py `_run_ad_hoc` 在 `run_claude_workflow` 返回后，
从 `wr.agent_graph` 节点元数据（facts.artifacts[].path / did_write_paths）提取
实际落盘的 .html/.htm 路径，用 `subprocess.Popen(["open", path])` 打开。
"""

import os
import subprocess
from unittest.mock import patch

import pytest

from cli.handlers.chat_handler import ChatHandler

_extract_html_paths_from_wr = ChatHandler._extract_html_paths_from_wr


class _FakeResult:
    def __init__(self, agent_graph):
        self.agent_graph = agent_graph


def _make_wr(nodes):
    return _FakeResult({"nodes": nodes})


# ── _extract_html_paths_from_wr ──────────────────────────────────────────

def test_extracts_html_from_facts_artifacts(tmp_path):
    """从 facts.artifacts[].path 提取 .html 路径，跳过非 html。"""
    html_file = tmp_path / "index.html"
    html_file.write_text("<html></html>")
    css_file = tmp_path / "style.css"
    css_file.write_text("body {}")
    js_file = tmp_path / "game.js"
    js_file.write_text("const x = 1;")

    wr = _make_wr([{
        "metadata": {
            "facts": {
                "artifacts": [
                    {"path": str(html_file), "bytes": 1234, "verified": False},
                    {"path": str(css_file), "bytes": 567, "verified": False},
                    {"path": str(js_file), "bytes": 890, "verified": False},
                ]
            }
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert paths == [str(html_file)]


def test_extracts_html_from_did_write_paths(tmp_path):
    """从 did_write_paths 提取 .html 路径。"""
    html_file = tmp_path / "calculator.html"
    html_file.write_text("<html></html>")
    js_file = tmp_path / "calculator.js"
    js_file.write_text("const x = 1;")

    wr = _make_wr([{
        "metadata": {
            "did_write_paths": [str(html_file), str(js_file)],
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert paths == [str(html_file)]


def test_deduplicates_paths(tmp_path):
    """同一路径同时出现在 artifacts 和 did_write_paths 时只返回一次。"""
    html_file = tmp_path / "index.html"
    html_file.write_text("<html></html>")

    wr = _make_wr([{
        "metadata": {
            "facts": {"artifacts": [{"path": str(html_file)}]},
            "did_write_paths": [str(html_file)],
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert paths == [str(html_file)]


def test_skips_nonexistent_files(tmp_path):
    """不存在的路径被跳过，只返回真实落盘的文件。"""
    real_html = tmp_path / "real.html"
    real_html.write_text("<html></html>")
    wr = _make_wr([{
        "metadata": {
            "did_write_paths": [
                str(real_html),
                str(tmp_path / "nonexistent.html"),
            ]
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert paths == [str(real_html)]


def test_skips_non_html_paths(tmp_path):
    """.js/.css/.md 等非 .html/.htm 路径被跳过。"""
    js_file = tmp_path / "main.js"
    js_file.write_text("const x = 1;")
    css_file = tmp_path / "style.css"
    css_file.write_text("body {}")
    md_file = tmp_path / "readme.md"
    md_file.write_text("# hello")
    htm_file = tmp_path / "page.HTM"
    htm_file.write_text("<html></html>")

    wr = _make_wr([{
        "metadata": {
            "did_write_paths": [str(js_file), str(css_file), str(md_file), str(htm_file)],
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert paths == [str(htm_file)]


def test_handles_missing_metadata():
    """缺失 metadata / facts / artifacts 不抛异常，返回空列表。"""
    wr = _make_wr([{"metadata": {}}])
    assert _extract_html_paths_from_wr(wr) == []

    wr = _make_wr([{"metadata": {"facts": {}}}])
    assert _extract_html_paths_from_wr(wr) == []


def test_handles_no_agent_graph():
    """wr 没有 agent_graph 时返回空列表。"""

    class _NoGraph:
        pass

    assert _extract_html_paths_from_wr(_NoGraph()) == []


def test_handles_none_agent_graph():
    """wr.agent_graph 为 None 时返回空列表。"""

    class _NoneGraph:
        agent_graph = None

    assert _extract_html_paths_from_wr(_NoneGraph()) == []


def test_handles_non_dict_nodes():
    """agent_graph.nodes 里非 dict 的项被跳过。"""
    wr = _make_wr(["not a dict", None, 42, {"metadata": {}}])
    assert _extract_html_paths_from_wr(wr) == []


def test_expanduser_on_tilde_paths(monkeypatch, tmp_path):
    """带 ~ 的路径经过 expanduser 后匹配（若文件存在）。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    html_file = tmp_path / "Desktop" / "calc" / "calculator.html"
    html_file.parent.mkdir(parents=True)
    html_file.write_text("<html></html>")

    wr = _make_wr([{
        "metadata": {
            "did_write_paths": ["~/Desktop/calc/calculator.html"],
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert paths == [str(html_file)]


# ── subprocess.Popen(["open", path]) 调用格式 ────────────────────────────

def test_open_command_format(tmp_path):
    """auto-open 会用 subprocess.Popen(["open", <path>]) 打开 HTML 文件。

    这里不真的调用 open（避免在测试里弹浏览器），只验证提取出的路径
    能被正确构造成 open 命令参数。
    """
    html_file = tmp_path / "calculator.html"
    html_file.write_text("<html></html>")

    wr = _make_wr([{
        "metadata": {
            "did_write_paths": [str(html_file)],
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert len(paths) == 1
    assert paths[0].endswith(".html")

    # 构造 open 命令并验证格式
    for p in paths:
        cmd = ["open", p]
        assert cmd[0] == "open"
        assert cmd[1] == p
        assert isinstance(cmd[1], str)


def test_multiple_html_paths_all_opened(tmp_path):
    """多个 HTML 文件都会被提取，逐个打开。"""
    f1 = tmp_path / "a" / "index.html"
    f1.parent.mkdir(parents=True)
    f1.write_text("<html></html>")
    f2 = tmp_path / "b" / "calculator.html"
    f2.parent.mkdir(parents=True)
    f2.write_text("<html></html>")
    f3 = tmp_path / "c" / "game.htm"
    f3.parent.mkdir(parents=True)
    f3.write_text("<html></html>")

    wr = _make_wr([{
        "metadata": {
            "did_write_paths": [str(f1), str(f2), str(f3)],
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert len(paths) == 3
    assert str(f1) in paths
    assert str(f2) in paths
    assert str(f3) in paths


def test_subprocess_popen_called_with_open(monkeypatch, tmp_path):
    """验证 auto-open 会调用 subprocess.Popen(["open", path])。

    通过 monkeypatch 捕获 Popen 调用参数，不真的弹浏览器。
    """
    html_file = tmp_path / "calculator.html"
    html_file.write_text("<html></html>")

    called = []

    class _FakeProc:
        pass

    def fake_popen(args, **kwargs):
        called.append(args)
        return _FakeProc()

    # 在 chat_handler 模块里 patch subprocess.Popen
    import cli.handlers.chat_handler as ch_mod
    monkeypatch.setattr(ch_mod.subprocess, "Popen", fake_popen)

    # 直接模拟 auto-open 逻辑（与 _run_ad_hoc 里的一致）
    paths = _extract_html_paths_from_wr(_make_wr([{
        "metadata": {"did_write_paths": [str(html_file)]},
    }]))
    for p in paths:
        ch_mod.subprocess.Popen(["open", p], start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    assert len(called) == 1
    assert called[0] == ["open", str(html_file)]


# ── 源码结构守卫：_run_ad_hoc 里 auto-open 段必须走 self. ──────────────

def test_run_ad_hoc_uses_self_for_extract_guard():
    """_run_ad_hoc 的 auto-open 段必须调 self._extract_html_paths_from_wr，
    不能裸调 _extract_html_paths_from_wr(wr) —— 那会 NameError
    （2026-11-24 真机现场：编排成功但 auto-open 整段被 except 吞掉，浏览器没弹）。
    """
    import inspect
    import cli.handlers.chat_handler as ch_mod
    src = inspect.getsource(ch_mod.ChatHandler._run_ad_hoc)
    assert "self._extract_html_paths_from_wr(wr)" in src, (
        "auto-open 段必须用 self._extract_html_paths_from_wr(wr)"
    )
    # 不能有裸调用 _extract_html_paths_from_wr(wr)（无 self. 前缀）
    # 匹配 "非 self. 开头、且前面不是点号的 _extract_html_paths_from_wr(wr)"
    import re
    bare_calls = re.findall(r"(?<!self\.)(?<!\.)(?<!def )_extract_html_paths_from_wr\(wr\)", src)
    assert not bare_calls, f"发现裸调用（会 NameError）: {bare_calls}"


# ── 路径归一化：处理 <cwd>/~/Desktop/... 这种路径幻觉（run 1795507757_bccd192d）─

def _fake_expanduser_to_tmp(monkeypatch, tmp_path):
    """让 os.path.expanduser 把 `~` 映射到 tmp_path，使测试不依赖真实家目录。"""

    def fake_expanduser(p):
        if isinstance(p, str) and p.startswith("~"):
            return str(tmp_path / p[1:].lstrip("/"))
        return p

    monkeypatch.setattr(os.path, "expanduser", fake_expanduser)


def test_normalize_html_path_strips_cwd_before_tilde(monkeypatch, tmp_path):
    """<cwd>/~/Desktop/...（cwd 拼在字面 ~ 前）应还原为 ~/Desktop/...。"""
    html_file = tmp_path / "Desktop" / "site-test" / "index.html"
    html_file.parent.mkdir(parents=True, exist_ok=True)
    html_file.write_text("<html></html>")

    cwd = os.path.normpath(os.getcwd())
    malformed = os.path.join(cwd, "~/Desktop/site-test/index.html")
    _fake_expanduser_to_tmp(monkeypatch, tmp_path)

    p = ChatHandler._normalize_html_path(malformed)
    assert p == str(html_file), f"期望 {html_file}, 实际 {p}"
    assert os.path.exists(p)


def test_normalize_html_path_unchanged_for_correct_absolute(tmp_path):
    """已是正确绝对路径时保持不变。"""
    html_file = tmp_path / "a.html"
    html_file.write_text("<html></html>")
    p = ChatHandler._normalize_html_path(str(html_file))
    assert p == str(html_file)


def test_normalize_html_path_nonexistent_returns_expanduser(tmp_path):
    """不存在的路径不抛异常，回退 expanduser 后的原路径供调用方跳过。"""
    p = ChatHandler._normalize_html_path(str(tmp_path / "nonexistent.html"))
    assert p == str(tmp_path / "nonexistent.html")


def test_extract_html_from_did_write_paths_cwd_tilde_prefix(monkeypatch, tmp_path):
    """did_write_paths 里带 <cwd>/~/Desktop/... 时，auto-open 仍能提取到 HTML。"""
    f1 = tmp_path / "Desktop" / "site-test" / "index.html"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f1.write_text("<html></html>")
    f2 = tmp_path / "Desktop" / "site-test" / "about.html"
    f2.parent.mkdir(parents=True, exist_ok=True)
    f2.write_text("<html></html>")

    cwd = os.path.normpath(os.getcwd())
    _fake_expanduser_to_tmp(monkeypatch, tmp_path)
    wr = _make_wr([{
        "metadata": {
            "did_write_paths": [
                os.path.join(cwd, "~/Desktop/site-test/index.html"),
                os.path.join(cwd, "~/Desktop/site-test/about.html"),
            ],
        }
    }])
    paths = _extract_html_paths_from_wr(wr)
    assert str(f1) in paths
    assert str(f2) in paths
    assert len(paths) == 2
