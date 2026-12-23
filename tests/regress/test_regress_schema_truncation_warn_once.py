"""回归: SchemaAdapter 截断 warning 只打一次 (不每轮刷屏).

2026-11-08 现场 (session 截图): 「工具数量 47 超过模型限制 32, 已截断为 32 个」
每轮 LLM 调用都 warning, 连刷 5 次。治法:
  1) SchemaAdapter 加 _truncation_warned 标志, 同实例只 warning 一次;
  2) get_schema_adapter 按模型名缓存实例, 否则每轮 new 一次标志永远 False, 去重失效。

守卫:
  A) 同一 adapter 实例 adapt() 两次超上限 → 只 warning 一次
  B) get_schema_adapter 同模型名返回同一实例 (缓存) — 去重生效的前提
  C) 不同模型名返回不同实例 (缓存 key 正确)
"""
import logging
from unittest.mock import patch

from core.multi_agent_v2.tools.schema import (
    SchemaAdapter,
    get_schema_adapter,
)


def _tools(n, cap):
    """造 n 个工具 dict (超过 cap 触发截断)."""
    return [{"type": "function", "function": {"name": f"t{i}", "description": "d", "parameters": {}}}
            for i in range(n)]


def test_truncation_warns_once_per_instance(caplog):
    """同一实例 adapt 两次都超上限 → 只有第一次 warning.

    用 qwen-turbo (max_tools=32, 小模型限额语义不动) 触发截断;
    2026-11-08 C05 把 DEFAULT_CONFIG 提到 128 后, 「default」不再被 47 工具
    触发截断, 改用仍限 32 的 qwen-turbo 档保住「超限触发 warn-once」前提。"""
    adapter = SchemaAdapter("qwen-turbo")
    adapter.adapt(_tools(47, 32))
    adapter.adapt(_tools(47, 32))
    hits = [r for r in caplog.records
            if "超过模型限制" in r.message and r.levelno == logging.WARNING]
    assert len(hits) == 1, f"截断 warning 应只打一次, 实际 {len(hits)} 次 (刷屏了)"


def test_get_schema_adapter_caches_same_model():
    """同模型名返回同一实例 — 截断去重跨轮生效的前提."""
    a1 = get_schema_adapter("agnus-x")
    a2 = get_schema_adapter("agnus-x")
    assert a1 is a2, "get_schema_adapter 未缓存同模型实例 → _truncation_warned 跨轮失效, warning 仍会刷屏"


def test_get_schema_adapter_distinct_per_model():
    """不同模型名返回不同实例 (缓存 key 不能全糊成一坨)."""
    a = get_schema_adapter("model-a")
    b = get_schema_adapter("model-b")
    assert a is not b, "不同模型名被错误缓存成同一实例"
