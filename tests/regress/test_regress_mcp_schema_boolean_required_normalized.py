"""回归守卫: MCP inputSchema 属性级布尔 required 必须归一化成 OpenAI 方言 (2026-11-07)。

## 根因 (cli.py 实跑: 全后端 400, 主/子代理零回复, 阻断弹窗验证)

growth-calendar MCP server 的工具 inputSchema 用 JSON Schema 2019-09 风格
**属性级布尔 `required: true`** (如 flex_add:
`"properties": {"task": {"type": "string", "required": true}}`)。该形态对
MCP (裸 JSON Schema) 合法, 但 MCP 工具进 OpenAI function-calling 参数方言时
被原样透传, 而该方言里 `required` 只能是**顶层字符串数组** — Agnes 网关严格
metaschema 校验直接 400: "Tool 6 function has invalid 'parameters' schema:
True is not of type 'array'"。携带该工具表的**所有** LLM 调用 (Agnes +
DeepSeek) 全灭 — 一个 server 的脏 schema 把整个 LLM 层打挂。

## 修法 (本文件钉住的行为)

`core/mcp/schema_normalize.py::normalize_function_schema` 单一来源:
属性级 `"required": true` 折进父对象 `"required"` 数组 (保语义),
`false`/非 list 值删除, 合规 schema 过一遍不变 (幂等)。三个注册面全部接入:
  - `tool_registry.py` 4 处 (热展开 / 常规展开 / agency 面 / MCP 工具面),
  - `awesome_mcp_manager.get_all_tool_definitions` (agency/expert 表),
  - `mcp_client.discover_tools` (多代理 MCP 客户端, get_tool_defs 的 parameters 来源)。

## 用例

1. 真实坏形状 (flex_add) 归一化 → 顶层 required 字符串数组, 属性级布尔消失;
2. `required: false` / 非 list 值删除, 不脑补成必需;
3. 合规 schema 幂等 (内置工具同样过这条归一化, 不许被改动);
4. 接线防线: 三个文件源码里注册点确实经过 normalize (防悄悄回退裸透传);
5. 端到端: `MCPClient.discover_tools` 驱动真实注册路径, `get_tool_defs()`
   产出的 OpenAI parameters 里 required 是字符串数组。
"""
import inspect

import pytest

from core.mcp.schema_normalize import normalize_function_schema


# growth-calendar flex_add 的真实形状 (2026-11-07 扫描器实抓)
def _bad_flex_add() -> dict:
    return {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "Task text", "required": True},
            "note": {"type": "string"},
        },
    }


def test_boolean_required_folded_into_parent_array():
    out = normalize_function_schema(_bad_flex_add())
    assert out["required"] == ["task"], f"必需语义丢失: {out!r}"
    assert "required" not in out["properties"]["task"], "属性级布尔未清: %r" % out
    assert "required" not in out["properties"]["note"]
    # 输入不被原地改 (纯函数)
    raw = _bad_flex_add()
    normalize_function_schema(raw)
    assert raw["properties"]["task"]["required"] is True


def test_false_and_nonlist_required_dropped():
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "string", "required": False},
            "b": {"type": "integer", "required": "yes"},
        },
    }
    out = normalize_function_schema(schema)
    assert "required" not in out, f"误脑补必需: {out!r}"
    assert "required" not in out["properties"]["a"]
    assert "required" not in out["properties"]["b"]


def test_compliant_schema_is_idempotent():
    """合规 OpenAI 方言 schema 过一遍 (且两遍) 语义不变 — 内置/好 MCP 工具不被动。"""
    good = {
        "type": "object",
        "properties": {"a": {"type": "string"}, "lst": {"type": "array", "items": {"type": "object"}}},
        "required": ["a"],
    }
    once = normalize_function_schema(good)
    assert once == good
    assert normalize_function_schema(once) == good


def test_nested_property_required_folds_into_its_own_parent():
    nested = {
        "type": "object",
        "properties": {
            "outer": {
                "type": "object",
                "properties": {"inner": {"type": "string", "required": True}},
            }
        },
    }
    out = normalize_function_schema(nested)
    assert "required" not in out, f"顶层被误折: {out!r}"
    assert out["properties"]["outer"]["required"] == ["inner"]
    assert "required" not in out["properties"]["outer"]["properties"]["inner"]


def test_registration_points_all_normalized():
    """接线防线: 三注册面源码里 inputSchema 出口必须过 normalize (防回退裸透传)。

    注: core/mcp/__init__.py 的 `from .awesome_mcp_manager import *` 把 L892 的
    模块级实例 (同名 `awesome_mcp_manager`) 顶到了包属性上 — 必须走 sys.modules
    拿真模块, 否则 inspect.getsource 拿到的是 AwesomeMCPManager 实例。
    """
    import sys

    import core.multi_agent_v2.tools.tool_registry as tr
    import importlib
    # import tr 已触发 core/mcp/__init__.py (schema_normalize 链); mcp_client 需显式拉进来
    mc = importlib.import_module("core.multi_agent_v2.tools.mcp_client")
    sn = sys.modules["core.mcp.schema_normalize"]
    am = sys.modules["core.mcp.awesome_mcp_manager"]

    tr_src = inspect.getsource(tr)
    assert "normalize_function_schema(tool.get(\"inputSchema\"" in tr_src, \
        "tool_registry 注册点回到裸透传"
    assert tr_src.count("normalize_function_schema(tool.get(\"inputSchema\"") >= 4, \
        "tool_registry 4 处注册点未全接入"
    assert "normalize_function_schema(tool_def.get(\"inputSchema\"" in inspect.getsource(am), \
        "awesome_mcp_manager agency 表未接入"
    assert "normalize_function_schema(tool_data.get(\"inputSchema\"" in inspect.getsource(mc), \
        "mcp_client discover_tools 未接入"
    # import 真实存在 (不是注释里的字符串)
    assert tr.normalize_function_schema is sn.normalize_function_schema
    assert am.normalize_function_schema is sn.normalize_function_schema
    assert mc.normalize_function_schema is sn.normalize_function_schema


@pytest.mark.asyncio
async def test_discover_tools_end_to_end_openai_params():
    """端到端: 真实注册路径 (discover_tools → tools 表 → get_tool_defs) 出口合规。"""
    from core.multi_agent_v2.tools.mcp_client import MCPClient

    client = MCPClient()
    client.servers = {"fake": object()}

    async def _fake_send(name, request):
        assert request["method"] == "tools/list"
        return {"jsonrpc": "2.0", "id": 2,
                "result": {"tools": [
                    {"name": "flex_add", "description": "x", "inputSchema": _bad_flex_add()},
                ]}}

    client._send_request = _fake_send
    await client.discover_tools()
    defs = client.get_tool_defs()
    params = defs[0]["function"]["parameters"]
    assert params["required"] == ["task"], f"OpenAI 方言 required 不是字符串数组: {params!r}"
    assert "required" not in params["properties"]["task"]
