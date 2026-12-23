"""回归守卫: 数组/对象参数被"二次编码成 JSON 字符串"时自动还原.

## 现场 (2026-10-20 orchestrate 探针)

```
⇢ 工具: orchestrate
✗ 【参数校验失败】工具 'orchestrate' 的参数不正确:
  1. 参数 'tasks' 类型错误: 期望 array(数组), 实际 str
```

模型明明想传 4 个任务，却把 `tasks` 序列化成了**字符串**
（`'[{"id": "arch", ...}]'`）。校验层直接判类型错误 → 白烧一轮 LLM 往返
（本轮环境单轮 20-25s，还带 429 退避）。

## 修法

`ToolRegistry.validate_arguments`：`array`/`object` 参数若是字符串且能
`json.loads` 成对应类型 → 原地还原（无损，不改变语义）；解析失败才报错。
"""
import json

from core.multi_agent_v2.tools.tool_registry import ToolDefinition, ToolRegistry


def _reg(params):
    reg = ToolRegistry()
    reg._initialized = True
    reg._mcp_registry = {}
    reg._tools = {"demo": ToolDefinition(
        name="demo", description="d", parameters=params, server="__builtin__")}
    return reg


SCHEMA = {
    "type": "object",
    "properties": {
        "tasks": {"type": "array", "description": "任务列表"},
        "opts": {"type": "object", "description": "选项"},
        "n": {"type": "integer"},
    },
    "required": ["tasks"],
}


def test_json_string_array_is_coerced():
    reg = _reg(SCHEMA)
    payload = [{"id": "arch", "prompt": "分析架构"}]
    args = {"tasks": json.dumps(payload, ensure_ascii=False)}
    ok, err = reg.validate_arguments("demo", args)
    assert ok is True, err
    assert args["tasks"] == payload, "校验后应还原成 list (handler 拿到的就是它)"


def test_json_string_object_is_coerced():
    reg = _reg(SCHEMA)
    args = {"tasks": [], "opts": '{"depth": 2}'}
    ok, err = reg.validate_arguments("demo", args)
    assert ok is True, err
    assert args["opts"] == {"depth": 2}


def test_garbage_string_still_rejected():
    reg = _reg(SCHEMA)
    args = {"tasks": "不是 JSON"}
    ok, err = reg.validate_arguments("demo", args)
    assert ok is False
    assert "tasks" in err and "array" in err


def test_wrong_container_type_not_coerced():
    """'{"a":1}' 冒充数组 → 不还原, 仍然报错。"""
    reg = _reg(SCHEMA)
    args = {"tasks": '{"a": 1}'}
    ok, err = reg.validate_arguments("demo", args)
    assert ok is False


def test_real_list_untouched():
    reg = _reg(SCHEMA)
    args = {"tasks": [1, 2], "n": "3"}
    ok, err = reg.validate_arguments("demo", args)
    assert ok is True, err
    assert args["tasks"] == [1, 2]
    assert args["n"] == 3  # 原有 integer 自动转换不回归
