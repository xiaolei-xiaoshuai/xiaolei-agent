"""回归: SchemaAdapter 默认/agnes 限额不得把尾部 MCP 工具整体切出 LLM 视野.

2026-11-08 C05 现场 (cli.py 全量验证, github-mcp ❌ 0 次工具调用):

  - get_tools_for_task 全量暴露: 内置工具在前, MCP 工具追加在后 (72 个);
  - C05 模型 agnes-3.0-flash 不在 MODEL_ADAPTERS → 落到 DEFAULT_CONFIG;
  - 旧 DEFAULT_CONFIG.max_tools=32, adapter.adapt() 做头部 tools[:32] 切片
    → 72 截 32, 幸存者全是内置工具, **全部 MCP 工具 (含 github-mcp 25 个)
    被切掉**, 模型根本看不见;
  - 模型遂退化成 execute_shell + curl, 末轮还把未执行的 tool-call XML
    当正文吐出来 → 0 次真实工具调用, 任务假成功。

修复 (同 commit):
  1) DEFAULT_CONFIG.max_tools 32→128 (未知模型按全量给, 对齐 OpenCode
     "靠 description 自择" 先例);
  2) MODEL_ADAPTERS 新增 "agnes" (模糊子串匹配兜住 agnes-2.5/3.0-flash
     任意命名) = 128;
  3) qwen-turbo 等小模型限额保持 32 不变 (token 紧张语义不动)。

守卫:
  A) DEFAULT 限额 ≥ 72 且全量工具表一个不切 (负工具名含 MCP 风格名,
     断言尾部 MCP 工具幸存 — 直接钉死 C05 症状);
  B) "agnes-3.0-flash" 走模糊匹配命中 agnes 档, 128 全量不切;
  C) qwen-turbo 仍限 32 (小模型限额语义不许被顺带改掉);
  D) 截断时仍只 warning (不刷屏) — 与 warn_once 守卫不重复, 这里只钉
     "限额生效" 本身。
"""
import logging

from core.multi_agent_v2.tools.schema import (
    DEFAULT_CONFIG,
    MODEL_ADAPTERS,
    SchemaAdapter,
    get_schema_adapter,
)


def _tools(n):
    """造 n 个 OpenAI 风格工具 dict; 后 1/4 用 MCP 风格名 (尾部幸存者语义)."""
    tools = []
    for i in range(n):
        if i < n * 3 // 4:
            name = f"builtin_t{i}"
        else:
            name = f"mcp_github_search_{i}"
        tools.append({
            "type": "function",
            "function": {"name": name, "description": "d", "parameters": {}},
        })
    return tools


def test_default_cap_not_slicing_mcp_tools(caplog):
    """C05 根因: DEFAULT 限额下 72 工具全量暴露, 尾部 MCP 工具必须幸存."""
    assert DEFAULT_CONFIG.max_tools >= 72, (
        f"DEFAULT_CONFIG.max_tools={DEFAULT_CONFIG.max_tools} 太小 — "
        f"72 工具全量表下头部切片会切掉全部 MCP 工具 (C05 复发)"
    )
    adapter = SchemaAdapter("unknown-model-zzz")
    with caplog.at_level(logging.WARNING):
        out = adapter.adapt(_tools(72))
    assert len(out) == 72, f"72 工具应全量暴露, 实际 {len(out)} — 又被切了"
    tail = [t["function"]["name"] for t in out[-18:]]
    assert any("mcp_github" in n for n in tail), "尾部 MCP 工具没进 LLM 视野"
    assert not [r for r in caplog.records if "超过模型限制" in r.message], (
        "全量暴露不该打截断 warning"
    )


def test_agnes_family_hits_128_profile():
    """C05 模型 agnes-3.0-flash: 模糊子串命中 agnes 档, 不切 72."""
    assert "agnes" in MODEL_ADAPTERS, "MODEL_ADAPTERS 缺 agnes 条目"
    adapter = get_schema_adapter("agnes-3.0-flash")
    assert adapter.config.name == "agnes", (
        f"agnes-3.0-flash 应模糊命中 agnes 档, 实际 {adapter.config.name}"
    )
    assert adapter.config.max_tools >= 72
    out = adapter.adapt(_tools(72))
    assert len(out) == 72, "C05 模型必须全量看到 MCP 工具"


def test_qwen_turbo_small_model_cap_preserved():
    """小模型限额是另一个语义, 不许被 DEFAULT 上调顺带改掉."""
    assert MODEL_ADAPTERS["qwen-turbo"].max_tools == 32
    adapter = get_schema_adapter("qwen-turbo")
    out = adapter.adapt(_tools(47))
    assert len(out) == 32, "qwen-turbo 限额 32 必须继续生效"
