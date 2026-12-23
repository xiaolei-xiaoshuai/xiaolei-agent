"""P3 reasoning 层回归: LLM 思考链落 artifacts/reasoning.md (2026-10-18 体检 P3)

根因: chat_stream_compat 已把 reasoning_content 序列化进 reply 的 JSON
(LLMResponse.reasoning_content → {"choices":[{"message":{"reasoning_content":...}}]}),
但 run_react 只把 reasoning 当 content 的 fallback 提取, 用完即弃 — 会话
"为什么这么做"的思考链没有独立落盘, 翻旧账时看不到推理过程。

修复位置 (core/multi_agent_v2/agents/react_core.py):
  - 模块级 _extract_reasoning_from_reply(reply) -> str (纯函数, 从 JSON 抽 reasoning)
  - run_react LLM 调用后: 提取 reasoning 存 ctx._reasoning_parts
  - run_react 收尾: record_artifact("reasoning", ...) 落 artifacts/reasoning.md

守卫目标 (hermetic, 不碰 ~/.xiaolei / 外网 / 真 LLM):
  1) _extract_reasoning_from_reply 从 JSON 抽 reasoning_content
  2) 无 reasoning 时返回空串 (不脑补)
  3) 坏 JSON / 非 JSON 不抛
  4) run_react 接线: 提取 + 存 ctx + 落 reasoning 档案
"""
import json

import pytest

from core.multi_agent_v2.agents import react_core


class TestExtractReasoning:
    def test_extracts_reasoning_from_json(self):
        reply = json.dumps({"choices": [{"message": {
            "content": "答案文本", "reasoning_content": "我先分析项目结构"}}]})
        assert react_core._extract_reasoning_from_reply(reply) == "我先分析项目结构"

    def test_empty_when_absent(self):
        assert react_core._extract_reasoning_from_reply("纯文本回复") == ""
        assert react_core._extract_reasoning_from_reply(
            json.dumps({"choices": [{"message": {"content": "x"}}]})) == ""

    def test_no_raise_on_bad_json(self):
        assert react_core._extract_reasoning_from_reply("{坏 JSON") == ""
        assert react_core._extract_reasoning_from_reply("") == ""

    def test_extracts_first_nonempty_reasoning(self):
        reply = json.dumps({"choices": [{"message": {
            "content": "", "reasoning_content": "第一轮思考"}},
            {"message": {"content": "", "reasoning_content": "第二轮思考"}}]})
        assert react_core._extract_reasoning_from_reply(reply) == "第一轮思考"


class TestRunReactWiring:
    def test_extracts_and_stores_reasoning(self):
        import inspect
        # reasoning 提取在中间件 on_llm_invoke (LLM 调用后), 非 run_react 本体
        src = inspect.getsource(react_core.ReActCoreMiddleware.on_llm_invoke)
        assert "_extract_reasoning_from_reply" in src, \
            "on_llm_invoke 必须调用提取函数"
        assert "_reasoning_parts" in src, "reasoning 必须存 ctx._reasoning_parts"

    def test_records_reasoning_artifact(self):
        import inspect
        src = inspect.getsource(react_core.run_react)
        assert 'record_artifact("reasoning"' in src or "record_artifact('reasoning'" in src, \
            "收尾必须 record_artifact('reasoning', ...) 落档案"
