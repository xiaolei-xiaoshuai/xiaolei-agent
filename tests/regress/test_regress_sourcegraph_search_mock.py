"""回归守卫: sourcegraph_search — 请求构造 + 结果解析 + 错误处理

根因 (2026-10-17, sourcegraph_search 工具 WIP):
  - 工具发真实外网 (Sourcegraph GraphQL), 测试宇宙 conftest 网络守卫默认拒绝
    非 localhost 请求 → 必须 mock urllib.request.urlopen 才能守卫行为
  - 无配套守卫前, 工具构造/解析/报错三路径无锁定, 易静默回归

守卫断言 (mock urllib.request.urlopen, 不触真实网络):
  A. 请求构造: 带 file_pattern/repo_pattern 时, 追加 file:/repo: 子句到 query
  B. 结果解析: FileMatch 命中 → ok=True + "找到 N 个匹配" + repo/path/行号预览
  C. 空结果: GraphQL 返回空 results → ok=True + "未找到匹配内容"
  D. 网络错误: urlopen 抛 URLError → ok=False + "sourcegraph 搜索失败"
  E. 空 query: 直接报错, 不触网络
"""
import json
import urllib.error

import pytest


def _make_resp(body: dict):
    """造一个类 urlopen 返回的 fake response (上下文管理器 + .read())"""
    class _Resp:
        def read(self) -> bytes:
            return json.dumps(body).encode("utf-8")
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
    return _Resp()


async def test_sourcegraph_builds_query_with_patterns(tmp_path, monkeypatch):
    """A: file_pattern/repo_pattern 正确追加到 GraphQL query"""
    from core.multi_agent_v2.tools import tool_registry

    captured = {}

    def fake_urlopen(req, timeout=15):
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        return _make_resp({"data": {"search": {"results": {"results": []}}}})

    monkeypatch.setattr(tool_registry, "urlopen", fake_urlopen, raising=False)
    # handler 内部 from urllib.request import urlopen 在函数体内局部导入,
    # 直接 patch urllib.request.urlopen 本体
    import urllib.request as _ur
    monkeypatch.setattr(_ur, "urlopen", fake_urlopen)

    r = await tool_registry._handle_sourcegraph_search({
        "query": "func main",
        "file_pattern": "*.go",
        "repo_pattern": "^github.com/x/",
    })
    assert r["ok"] is True, f"mock 空结果应 ok=True, 实得 {r}"
    assert "未找到" in r["data"], f"应提示未找到, 实得 {r['data']!r}"

    q = captured["payload"]["variables"]["query"]
    assert "file:*.go" in q, f"file_pattern 应追加为 'file:*.go', 实得 {q!r}"
    assert "repo:^github.com/x/" in q, f"repo_pattern 应追加为 'repo:', 实得 {q!r}"
    assert captured["method"] == "POST", "Sourcegraph GraphQL 走 POST"
    assert "sourcegraph.com/.api/graphql" in captured["url"]


async def test_sourcegraph_parses_filematches(tmp_path, monkeypatch):
    """B: FileMatch 命中 → 输出 repo/path/行号/预览"""
    from core.multi_agent_v2.tools import tool_registry
    import urllib.request as _ur

    body = {"data": {"search": {"results": {"results": [
        {
            "__typename": "FileMatch",
            "repository": {"name": "github.com/foo/bar"},
            "file": {"path": "main.go"},
            "lineMatches": [
                {"lineNumber": 42, "preview": "func main() {}"},
            ],
        }
    ]}}}}
    monkeypatch.setattr(_ur, "urlopen", lambda req, timeout=15: _make_resp(body))

    r = await tool_registry._handle_sourcegraph_search({
        "query": "func main", "max_results": 5,
    })
    assert r["ok"] is True, f"命中应 ok=True, 实得 {r}"
    assert "github.com/foo/bar" in r["data"], f"应含 repo 名, 实得 {r['data']!r}"
    assert "main.go" in r["data"], f"应含文件路径, 实得 {r['data']!r}"
    assert "42" in r["data"], f"应含行号, 实得 {r['data']!r}"
    assert "func main" in r["data"], f"应含预览文本, 实得 {r['data']!r}"


async def test_sourcegraph_empty_results(tmp_path, monkeypatch):
    """C: 空结果列表 → ok=True + 未找到提示"""
    from core.multi_agent_v2.tools import tool_registry
    import urllib.request as _ur
    monkeypatch.setattr(
        _ur, "urlopen",
        lambda req, timeout=15: _make_resp({"data": {"search": {"results": {"results": []}}}}),
    )
    r = await tool_registry._handle_sourcegraph_search({"query": "xyz_not_there"})
    assert r["ok"] is True, f"空结果应 ok=True (非报错), 实得 {r}"
    assert "未找到" in r["data"], f"应提示未找到, 实得 {r['data']!r}"


async def test_sourcegraph_network_error(tmp_path, monkeypatch):
    """D: urlopen 抛 URLError → ok=False + 失败提示"""
    from core.multi_agent_v2.tools import tool_registry
    import urllib.request as _ur

    def raise_err(req, timeout=15):
        raise urllib.error.URLError("simulated network down")

    monkeypatch.setattr(_ur, "urlopen", raise_err)
    r = await tool_registry._handle_sourcegraph_search({"query": "func main"})
    assert r["ok"] is False, f"网络错误应 ok=False, 实得 {r}"
    assert "sourcegraph 搜索失败" in r["error"], f"错误应含失败文案, 实得 {r['error']!r}"


async def test_sourcegraph_empty_query_errors_without_network(tmp_path, monkeypatch):
    """E: 空 query → 直接报错, 不触 urlopen"""
    from core.multi_agent_v2.tools import tool_registry
    import urllib.request as _ur

    called = {"n": 0}

    def spy(req, timeout=15):
        called["n"] += 1
        return _make_resp({"data": {"search": {"results": {"results": []}}}})

    monkeypatch.setattr(_ur, "urlopen", spy)
    r = await tool_registry._handle_sourcegraph_search({"query": ""})
    assert r["ok"] is False, f"空 query 应 ok=False, 实得 {r}"
    assert "query" in r["error"], f"报错应提示需要 query, 实得 {r['error']!r}"
    assert called["n"] == 0, f"空 query 不应触网络, 实际调用 {called['n']} 次"
