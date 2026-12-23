"""MCP inputSchema (JSON Schema) → OpenAI function-calling parameters 归一化。

2026-11-07 事故 (P0, 全后端 400 致 LLM 全挂): growth-calendar MCP server 的工具
schema 用 2019-09 风格**属性级布尔 `required: true`** (如
`"properties": {"task": {"type": "string", "required": true}}`)。该形态在 JSON
Schema 2019-09 合法, 但 OpenAI function 方言里 `required` 只能是**顶层字符串数组**;
Agnes 网关对 tools 载荷做严格 metaschema 校验 → 400
("Tool 6 function has invalid 'parameters' schema: True is not of type 'array'") →
携带该工具表的**所有** LLM 调用 (Agnes + DeepSeek) 全灭, 主/子代理零回复。

MCP 协议的 inputSchema 就是裸 JSON Schema, 透传进 OpenAI 方言即踩雷。本模块是
单一来源: 所有 MCP 工具进 registry / agency 表 / 多代理 MCP 客户端前必须过一遍
`normalize_function_schema()`。

规则 (幂等, 不改输入, 不脑补):
  - 属性级 `"required": true` (2019-09 遗留) → 属性名折进**父对象**的 `"required"`
    数组 (保住「该属性必需」语义);
  - 属性级 `"required": false` 或其它非 list 值 → 删除 (OpenAI 方言无此概念);
  - 顶层/嵌套 `"required"` 若为 list → 保留并字符串化 (防非 str 混入);
  - schema 承载键 (properties/items/anyOf/oneOf/allOf/…) 递归处理;
    `default`/`examples` 等数据键**不递归** (防误伤字面量里恰好叫 required 的键);
  - 已符合 OpenAI 方言的 schema 过一遍后语义不变 (幂等)。

纯函数, 零依赖 — 不 import 任何项目模块, 供 tool_registry / awesome_mcp_manager /
多代理侧 mcp_client 三处注册点共用。
"""
from typing import Any

__all__ = ["normalize_function_schema"]

# JSON Schema 里"值是 schema 节点"的键 — 只有这些键下的 dict/list 需要递归清理;
# 其余键 (default / examples / const / enum 值…) 是数据, 原样保留。
_SCHEMA_KEYS = (
    "items", "additionalProperties", "propertyNames",
    "anyOf", "oneOf", "allOf", "not", "if", "then", "else",
    "dependentSchemas", "definitions", "$defs",
)


def _sanitize(node: Any) -> Any:
    """递归清理 schema 节点; 属性级布尔 required 折进父对象 required 数组。"""
    if not isinstance(node, dict):
        if isinstance(node, list):
            return [_sanitize(v) if isinstance(v, (dict, list)) else v for v in node]
        return node
    out: dict = {}
    required_list = [str(x) for x in node["required"]] if isinstance(node.get("required"), list) else []
    for key, val in node.items():
        if key == "required":
            continue  # 已在 required_list 收口 (非 list 值直接丢弃)
        if key == "properties" and isinstance(val, dict):
            props = {}
            for pk, pv in val.items():
                if isinstance(pv, dict):
                    # 属性级布尔 required (2019-09 遗留): 折进本对象 required
                    if pv.get("required") is True and pk not in required_list:
                        required_list.append(pk)
                    props[pk] = _sanitize(pv)
                else:
                    props[pk] = pv
            out["properties"] = props
        elif key in _SCHEMA_KEYS:
            out[key] = _sanitize(val)
        else:
            out[key] = val
    if required_list:
        out["required"] = required_list
    return out


def normalize_function_schema(schema: Any) -> Any:
    """MCP inputSchema → OpenAI function parameters 方言 (见模块 docstring)。

    非 dict 输入 (None / {} / 异常形态) 原样返回, 不脑补不抛。幂等。
    """
    if not isinstance(schema, dict):
        return schema
    return _sanitize(schema)
