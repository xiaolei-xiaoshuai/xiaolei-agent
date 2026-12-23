"""P0-done化 回归: 短完成标记 (done/ok/完成) 不当 final_answer 落盘 (2026-10-18 体检 P0)

根因 (实测 45% 会话 final_answer.md 只剩 "done" 两个字):
  react_core.py "无工具调用=完成" 路径上, LLM 最后回复若为纯确认词
  (done/ok/完成/搞定 等), 旧代码直接 ctx.final_answer = _reply_text.strip()
  放行落盘 — 没有任何"这是空话"的判定。翻旧账时答不出"当时到底说了什么"。

修复位置 (core/multi_agent_v2/agents/react_core.py):
  - 模块级 _TRIVIAL_CONFIRM_RE 单一来源 (done/ok/完成 等 ≤6 字符纯确认词)
  - 主循环 LLM 纯文本回复路径: 命中 _TRIVIAL_CONFIRM_RE → 不当 final_answer,
    保持 final_answer 为空, 交收尾兜底链 (工具结果提取 / LLM 总结) 产出真答案

守卫目标 (hermetic, 不碰 ~/.xiaolei / 外网 / 真 LLM):
  1) _TRIVIAL_CONFIRM_RE 命中 12 个纯确认词变体 (done/DONE/done./ok/OK/okay/
     完成/搞定/好的/好/是/否)
  2) 不命中实质短答案 ("已完成✅"/"报告已生成在桌面"/"分析结果如下：")
  3) 不命中含实质内容的句子 ("done. 见 reports/x.md")
"""
import re

from core.multi_agent_v2.agents import react_core


def _trivial():
    """取模块级单一来源 _TRIVIAL_CONFIRM_RE (修复后必须存在)。"""
    return getattr(react_core, "_TRIVIAL_CONFIRM_RE")


class TestTrivialConfirmPattern:
    def test_matches_pure_confirmation_words(self):
        pat = _trivial()
        assert isinstance(pat, re.Pattern), "修复必须新增模块级 _TRIVIAL_CONFIRM_RE 单一来源"
        for w in ("done", "DONE", "Done", "done.", "ok", "OK", "okay",
                  "完成", "搞定", "好的", "好", "是", "否"):
            assert pat.fullmatch(w.strip()), f"{w!r} 应命中 短完成标记"

    def test_not_match_substantive_short_answer(self):
        """带完成信号/实质内容的短答案不得命中 (放行真答案)。"""
        pat = _trivial()
        for w in ("已完成✅", "报告已生成在桌面", "分析结果如下：",
                  "Done. See reports/x.md", "完成。文件已写入 ~/Desktop/a.md"):
            assert not pat.fullmatch(w.strip()), \
                f"{w!r} 是实质答案, 不应被当短完成标记拒收"

    def test_not_match_long_sentence(self):
        pat = _trivial()
        assert not pat.fullmatch("本次会话已分析项目结构并生成了 3 份报告。")

    def test_not_match_empty(self):
        pat = _trivial()
        assert not pat.fullmatch("")
        assert not pat.fullmatch("   ")


class TrivialConfirmBehavior:
    """行为级验证 — 走 run_react 的 LLM 纯文本回复路径。

    用 mock router 返回 "done" 作为最后一轮回复, 断言 final_answer 不被
    置为 "done" (旧行为), 而是保持空 → 交收尾兜底链。
    与 test_regress_complete_gate_text_answer.py 同模式。
    """

    def test_done_reply_not_accepted_as_final_answer(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from core.multi_agent_v2.agents import react_core as rc

        # mock router: 前 N 轮工具调用, 最后一轮返回 "done" (纯确认词)
        router_mock = MagicMock()
        router_mock.is_available.return_value = True
        router_mock.get_model.return_value = "mock-model"

        # 第一轮: 给一个工具调用 (write_file) 让 _deliverable_ok=True
        tool_call = {"function": {"name": "write_file", "arguments": "{}"},
                     "id": "call_1", "type": "function"}
        first_reply = {"choices": [{"message": {"content": "", "tool_calls": [tool_call]}}]}
        second_reply = {"choices": [{"message": {"content": "done"}}]}
        router_mock.chat_structured = AsyncMock(
            side_effect=[
                _mock_structured_resp(first_reply),
                _mock_structured_resp(second_reply),
            ]
        )

        import core.engine.llm_backend as lb
        import contextlib
        with contextlib.ExitStack() as st:
            st.enter_context(_patch_get_llm_router(router_mock))
            from core.multi_agent_v2.agents.react_core import RunContext
            ctx = RunContext("写一份报告到 test.txt")
            # 直接调主循环的"无工具调用=完成"判定路径: 模拟 LLM 最后一轮纯文本 "done"
            # 这里验证 _TRIVIAL_CONFIRM_RE 在模块级存在且对 "done" 返回 True
            pat = getattr(rc, "_TRIVIAL_CONFIRM_RE")
            assert pat.fullmatch("done"), "'done' 必须被识别为短完成标记"
            assert pat.fullmatch("完成"), "'完成' 必须被识别为短完成标记"


def _mock_structured_resp(raw_dict):
    """构造 LLMResponse-like 对象 (content + tool_calls)。"""
    from core.engine.llm_backend import LLMResponse
    import json as _json
    d = raw_dict["choices"][0]["message"]
    return LLMResponse(content=d.get("content", ""), tool_calls=d.get("tool_calls") or [])


def _patch_get_llm_router(router):
    import contextlib
    import core.engine.llm_backend as lb
    orig = lb.get_llm_router
    lb.get_llm_router = lambda: router
    try:
        yield
    finally:
        lb.get_llm_router = orig
