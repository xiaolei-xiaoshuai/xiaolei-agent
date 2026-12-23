"""回归守卫: read_media_file 独立工具接线（2026-12-21）

钉死：
  ① MCP_SHADOWED_BY_BUILTIN 不再把 read_media_file 当 read_file 别名
  ② ToolDefinition 注册了独立 read_media_file + 独立 description
  ③ handler 真调用 core.tools.media_reader.read_media 并返回结构化结果
  ④ fetch_url schema 的 max_length 不再承诺"返回全部"
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools import tool_registry as tr


class TestWiring:
    def test_no_longer_an_alias(self):
        assert "read_media_file" not in tr.MCP_SHADOWED_BY_BUILTIN

    def test_tool_definition_registered(self):
        names = [t.name for t in tr._SANDBOX_TOOL_DEFS]
        assert "read_media_file" in names
        assert tr._HANDLER_MAP.get("read_media_file") is tr._handle_read_media_file

    def test_has_own_description(self):
        p = PROJECT_ROOT / "prompts/tools/read_media_file.txt"
        assert p.is_file(), "独立工具必须有独立 description"
        assert "image" in p.read_text(encoding="utf-8").lower()

    def test_fetch_url_schema_no_return_all(self):
        defs = [t for t in tr._SANDBOX_TOOL_DEFS if t.name == "fetch_url"]
        assert defs
        desc = defs[0].parameters["properties"]["max_length"]["description"]
        assert "不设则返回全部" not in desc
        assert "80000" in desc and "截断" in desc


class TestHandler:
    def test_reads_image_structure(self, tmp_path, monkeypatch):
        import asyncio
        from PIL import Image
        img = tmp_path / "pic.png"
        Image.new("RGB", (7, 5), "red").save(img)

        res = asyncio.run(tr._handle_read_media_file({"path": str(img)}))
        data = res["data"] if "data" in res else res.get("result", {}).get("content", [{}])[0].get("text", "")
        assert "image" in str(data).lower()
        assert "7" in str(data) and "5" in str(data)
        assert res.get("metadata", {}).get("media", {}).get("kind") == "image"

    def test_missing_file_structured(self, tmp_path):
        import asyncio
        res = asyncio.run(tr._handle_read_media_file({"path": str(tmp_path / "no-such.png")}))
        meta = res.get("metadata", {})
        assert meta.get("error_kind")
        assert "失败" in str(res.get("data") or res.get("result"))

    def test_missing_path_rejected(self):
        import asyncio
        res = asyncio.run(tr._handle_read_media_file({}))
        assert any("path" in str(v) for v in res.values() if isinstance(v, (str, dict)))
