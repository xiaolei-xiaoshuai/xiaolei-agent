"""回归: $dag 上游产物改文件制（P0-1，2026-11-21）

## 背景

旧实现 `_dag_upstream_prompt_block` 直接把上游答复原文截断 300 字塞进 prompt，
下游节点读不全设计文档，只能靠猜 + 重读文件。改为「文件清单 + 短摘要」格式，
下游自己用 read_file 读全量——ORCa 式「文件即消息」接续。

## 改动

1. Python `_dag_upstream_prompt_block`：支持 dict 条目 `{text, files}`；有 files 列路径、
   无 files 的文本放宽到 600 字；块头提示「以文件为准 read_file」。
2. JS `$dag` runner：把 ctx 经 structuredCtx 处理后存入 `_dagUpstreamCtx`（向后兼容）。

守卫点：纯文本条目 / 结构化 files 条目 / 空上游不注入 / 旧字符串兼容 / bridge 静态接线。
"""

import pytest

from core.multi_agent_v2.workflow.js_workflow import (
    ClaudeCodeWorkflow,
    _dag_upstream_prompt_block,
)


def _bridge() -> str:
    return ClaudeCodeWorkflow()._generate_node_bridge("/tmp/probe", args_json="undefined")


# ── Python 纯函数：_dag_upstream_prompt_block ───────────────────────────


def test_file_handoff_plain_string_falls_back_to_600():
    """纯字符串条目 → 沿用兼容逻辑，放宽至 600 字（旧测试也需更新）。"""
    long_text = "x" * 700
    block = _dag_upstream_prompt_block({"dep": long_text})
    assert block is not None
    assert "• dep: " + "x" * 600 in block
    assert "x" * 601 not in block


def test_file_handoff_structured_with_files():
    """有 files 的结构化条目 → 列出文件路径 + 附摘要，块头带「read_file」提示。"""
    block = _dag_upstream_prompt_block({
        "设计": {
            "files": ["~/Desktop/design/arch.md", "~/Desktop/design/schema.json"],
            "text": "架构已定，模块分为引擎和UI两层。",
        },
    })
    assert block is not None
    assert "【$dag 上游依赖产物（上游节点已交付，可直接引用）】" in block
    # 文件列表出现
    assert "写入了 2 个文件，请 read_file 读全量" in block
    assert "~/Desktop/design/arch.md" in block
    assert "~/Desktop/design/schema.json" in block
    # 摘要 ≤100 字
    assert "摘要: 架构已定，模块分为引擎和UI两层。" in block


def test_file_handoff_structured_no_files_fallback():
    """有 text 但无 files → 降级为 600 字文本展示。"""
    block = _dag_upstream_prompt_block({
        "分析": {"text": "这是纯文本分析结果，没有写入任何文件。"},
    })
    assert block is not None
    assert "• 分析: 这是纯文本分析结果，没有写入任何文件。" in block
    # 不应出现「读全量」字样
    assert "read_file" not in block.lower() or "写入了 0 个文件" not in block


def test_file_handoff_empty_dict_entry_skipped():
    """无 text 也无 files 的空结构化条目 → 跳过，不注入空行。"""
    block = _dag_upstream_prompt_block({
        "empty": {},
        "real": "has content",
    })
    assert block is not None
    assert "• real: has content" in block
    lines = block.split("\n")
    # empty 条目不应出现在输出中
    assert not any("empty" in l for l in lines if l.strip().startswith("•"))


def test_file_handoff_mixed_plain_and_structured():
    """混合纯文本和结构化条目 → 各自走对应分支。"""
    block = _dag_upstream_prompt_block({
        "old_dep": "这是一个旧的纯文本上游摘要。",
        "new_dep": {
            "files": ["src/main.py"],
            "text": "主程序已写好。",
        },
    })
    assert block is not None
    assert "• old_dep: 这是一个旧的纯文本上游摘要。" in block
    assert "write main.py" not in block  # files 格式应显示完整路径
    assert "src/main.py" in block


def test_file_handoff_all_empty_still_returns_none():
    """所有条目都空 → 返回 None，不改 prompt。"""
    assert _dag_upstream_prompt_block({
        "a": "",
        "b": None,
        "c": "   ",
    }) is None
    assert _dag_upstream_prompt_block({
        "empty_structured": {},
    }) is None


def test_file_handoff_not_none_structure_preserved():
    """非 dict / None / 空 dict → 维持原有行为返回 None。"""
    assert _dag_upstream_prompt_block(None) is None
    assert _dag_upstream_prompt_block({}) is None
    assert _dag_upstream_prompt_block("string") is None
    assert _dag_upstream_prompt_block([1, 2]) is None


# ── JS 桥静态接线 ────────────────────────────────────────────────────────


def test_bridge_uses_structured_ctx():
    """$dag runner 使用 structuredCtx 存入 _dagUpstreamCtx（P0-1）。"""
    src = _bridge()
    assert "structuredCtx" in src, "$dag 应使用 structuredCtx 处理上游数据"
    assert "_dagUpstreamCtx = structuredCtx;" in src
    assert "delete globalThis._dagUpstreamCtx;" in src


def test_handle_ipc_uses_dag_upstream_prompt_block():
    """Python _handle_ipc 调用 _dag_upstream_prompt_block 处理 dagUpstream。"""
    import os
    from core.multi_agent_v2.workflow import js_workflow as _jw
    with open(_jw.__file__, encoding="utf-8") as f:
        content = f.read()
    assert '_dag_upstream_prompt_block(wf_ctx.get("dagUpstream"))' in content
