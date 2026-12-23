"""P0-1 回归: 最终答案不被原始 LLM JSON chunk 污染。

根因链路 (react_core.py + llm_backend.py):
  router.chat() 在 content 空 + 悬空 tool_call 时返回原始 JSON chunk
  ({"choices":[{"message":{"content":"","tool_calls":[...]}}]})。
  总结兜底路径拿 final_resp → _extract_text_from_json 提取；
  content 空时旧实现返回 ""，原始 JSON 字符串被原样保留并写入 v2_result.txt。

修复位置:
  react_core.py  _extract_text_from_json / _is_raw_json_chunk / _final_answer_guard
  react_core.py  2157/2203/2224/2232 四处兜底 + 2270 落盘前最后一道守卫

守卫目标 (2026-09-17 v2_result.txt 坏交付物):
  悬空 tool_call 的 raw JSON chunk 不得进入 final_answer / 落盘。
"""
import json

from core.multi_agent_v2.agents.react_core import (
    _extract_text_from_json,
    _final_answer_guard,
    _is_raw_json_chunk,
    _JSON_EMPTY_REPLY,
)


def _raw_chunk_dangling_tool_call() -> str:
    """模拟 router.chat 返回的悬空 tool_call 原始块（content 空）。"""
    return json.dumps({
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call_1", "type": "function",
                     "function": {"name": "read_file", "arguments": "{}"}}
                ],
            }
        }]
    }, ensure_ascii=False)


class TestExtractTextFromJson:
    def test_dangling_tool_call_returns_sentinel(self):
        """悬空 tool_call 块 → 返回哨兵（不再是空串，调用方可区分提取失败）"""
        assert _extract_text_from_json(_raw_chunk_dangling_tool_call()) == _JSON_EMPTY_REPLY

    def test_real_content_extracted(self):
        block = json.dumps({"choices": [{"message": {"content": "这是真实总结文本" * 10}}]})
        assert "这是真实总结文本" in _extract_text_from_json(block)

    def test_reasoning_content_extracted_when_content_empty(self):
        """P0-1A: content 空但 reasoning_content 非空 → 返回 reasoning（避免思考模型回复被吞）"""
        block = json.dumps({
            "choices": [{"message": {
                "content": "",
                "reasoning_content": "这是推理得到的答案",
                "tool_calls": [{"id": "c", "type": "function",
                                 "function": {"name": "x", "arguments": "{}"}}],
            }}]
        })
        assert _extract_text_from_json(block) == "这是推理得到的答案"


class TestIsRawJsonChunk:
    def test_dangling_chunk_is_raw(self):
        assert _is_raw_json_chunk(_raw_chunk_dangling_tool_call()) is True

    def test_real_content_not_raw(self):
        block = json.dumps({"choices": [{"message": {"content": "正常文本" * 20}}]})
        assert _is_raw_json_chunk(block) is False

    def test_plain_text_not_raw(self):
        assert _is_raw_json_chunk("这是一份纯文本报告") is False

    def test_reasoning_only_chunk_is_raw(self):
        """content 空 + reasoning 非空 + 悬空 tool_call → 仍是 raw 块（reasoning 不是交付物正文）"""
        block = json.dumps({"choices": [{"message": {
            "content": "", "reasoning_content": "推理",
            "tool_calls": [{"id": "c", "type": "function",
                             "function": {"name": "x", "arguments": "{}"}}]}}]})
        # raw 判定只看 content 是否全空；reasoning 不改变"悬空块"本质
        assert _is_raw_json_chunk(block) is True


class TestFinalAnswerGuard:
    def test_rejects_dangling_chunk(self):
        assert _final_answer_guard(_raw_chunk_dangling_tool_call()) == ""

    def test_rejects_sentinel(self):
        assert _final_answer_guard(_JSON_EMPTY_REPLY) == ""

    def test_passes_real_text(self):
        text = "这是一份足够长的分析报告正文，覆盖项目概况与技术栈。"
        assert _final_answer_guard(text) == text

    def test_passes_non_json(self):
        assert _final_answer_guard("纯文本") == "纯文本"
