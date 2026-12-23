"""回归: fetch_url JSON 数组响应自动做紧凑投影 (top-N × 关键字段 + fields/per_page 参数)。

根因 (2026-09-21 GitHub 任务事故): GitHub search 等 API 返回完整 JSON dump,
撞 4k 工具输出截断线只剩残片 → 模型被迫自传 max_length 硬扛、还会"补抓",
报告随后泛化（不引用实抓数据）。修复 = 工具层投影, 不依赖 plan。

修复位置:
  - core/multi_agent_v2/tools/tool_registry.py: _project_json_items() + _handle_fetch_url 接线
  - fetch_url 工具 schema 新增 fields/per_page 可选参数
守卫目标 (hermetic: monkeypatch _http_get, 不碰外网):
  1) dict 含 items 列表 (GitHub search 形态) → 投影而非全量 JSON dump
  2) 默认 per_page=15: 第 16 条起不展示; total_count 提示保留
  3) fields 参数限定每条目字段; per_page 控制条数
  4) 顶层 list 也投影; 无 list 字段的 dict 保持旧行为 (JSON dump)
"""
import asyncio
import json

import pytest

import core.multi_agent_v2.tools.tool_registry as tr


def _run(handler_coro):
    return asyncio.run(handler_coro)


def _gh_search_json(n=20):
    return json.dumps({
        "total_count": n,
        "incomplete_results": False,
        "items": [
            {"full_name": f"owner{i}/repo{i}", "description": f"desc {i}",
             "stargazers_count": i * 10, "language": "Python",
             "html_url": f"https://github.com/owner{i}/repo{i}"}
            for i in range(n)
        ],
    })


@pytest.fixture
def fake_github_http(monkeypatch):
    async def _fake_http_get(url, timeout=10):
        return _gh_search_json()
    monkeypatch.setattr(tr, "_http_get", _fake_http_get)
    return _fake_http_get


def test_dict_with_items_projected_not_dumped(fake_github_http):
    out = _run(tr._handle_fetch_url({"url": "https://api.github.com/search/repositories?q=python"}))
    assert out["ok"]
    data = out["data"]
    assert data.startswith("[JSON 投影]"), f"应走投影: {data[:80]}"
    assert "owner0/repo0" in data and "owner14/repo14" in data
    assert "owner15/repo15" not in data, "默认 per_page=15, 第 16 条不应展示"
    assert "total_count=20" in data, "源数据总量提示必须保留"
    assert len(data) < 4000, "投影后必须落在 4k 截断线内"
    assert '"language": "Python"' not in data, "不应再有全量 JSON dump 形态"


def test_fields_and_per_page_params(fake_github_http):
    out = _run(tr._handle_fetch_url({
        "url": "https://api.github.com/search/repositories?q=python",
        "per_page": 3,
        "fields": ["full_name", "stargazers_count"],
    }))
    data = out["data"]
    assert "展示前 3 条" in data
    assert "owner2/repo2" in data and "owner3/repo3" not in data
    assert "stargazers_count=20" in data
    assert "description" not in data, "fields 显式指定后不得夹带其它字段"
    # extra_context 要告诉模型如何取更多, 而不是让它调 max_length
    ex = "\n".join(out.get("_extra_contexts", []))
    assert "per_page" in ex


def test_top_level_list_projected(fake_github_http, monkeypatch):
    async def _fake(url, timeout=10):
        return json.dumps([{"name": f"lib{i}", "summary": f"s{i}"} for i in range(6)])
    monkeypatch.setattr(tr, "_http_get", _fake)
    out = _run(tr._handle_fetch_url({"url": "https://example.com/api/list"}))
    assert out["ok"]
    assert out["data"].startswith("[JSON 投影]")
    assert "共 6 条" in out["data"] and "lib5" in out["data"]


def test_non_array_json_keeps_legacy_dump(fake_github_http, monkeypatch):
    async def _fake(url, timeout=10):
        return json.dumps({"name": "solo", "stargazers_count": 1})
    monkeypatch.setattr(tr, "_http_get", _fake)
    out = _run(tr._handle_fetch_url({"url": "https://api.github.com/repos/owner/repo"}))
    assert out["ok"]
    assert '"name": "solo"' in out["data"], "无 list 字段的 dict → 保持原 JSON dump 行为"


def test_tool_schema_declares_new_params():
    tool = next((t for t in tr._SANDBOX_TOOL_DEFS if t.name == "fetch_url"), None)
    assert tool is not None
    props = tool.parameters.get("properties", {})
    assert "fields" in props and "per_page" in props, "schema 必须声明新参数, LLM 才知道能传"
