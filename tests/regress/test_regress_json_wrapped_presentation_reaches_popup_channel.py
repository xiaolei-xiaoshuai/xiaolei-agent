"""回归守卫: JSON 包裹的方案呈示文本必须到达 on_plan_check 捕获侧 (2026-11-07)。

## 根因 (cli.py 实跑 session 87309558: LLM 停下给了三条路, 屏幕无编号选项)

方案呈示弹窗数据通道 (decision_points 契约 → LLM 自发编号方案 →
ClarificationMiddleware.on_plan_check 捕获 ≥2 编号行 + 呈示语义 →
ctx.clarification_options → run_react 结果 → CLI select_option 弹窗) 中段全绿,
但实跑不弹。根因是**记账层存了 JSON 壳**:

  `router.chat_stream_compat` 返回 OpenAI 风格 JSON 串
  ({"choices":[{"message":{"content":"...\\n..."}}]}), 纯文本轮轮末记账
  `ctx._pending_reply = _last_reply` (旧实现, _last_reply = 原始 JSON) —
  JSON 壳把真实换行转义成字面量 \\n, ClarificationMiddleware 的行锚定正则
  (parse_numbered_options `^\\s*(\\d{1,2})[.、)]` re.MULTILINE) 对壳文本
  直接失配 → 方案呈示捕获是死代码 → 选项清单流进答案卡, 弹窗从不出现。

## 修法 (本文件钉住的行为)

react_core 纯文本轮记账改存 **unpack 后的正文** (`_plain`, 即
_extract_text_from_json 的提取结果; 悬空 chunk 提取失败退回原始值,
与旧行为一致)。下游消费者 (on_tool_invoke / _declared_answer_without_file /
轮末 answer 提取) 都带 JSON 兜底提取, 喂纯文本是等价或更优输入。

## 测试策略

mock router 按**生产 chat_stream_compat 的 JSON 形态**回呈示文本
(真实换行在 JSON 里被转义), 驱动真 run_react 主循环:
  - 正例: 呈示动词 (挑一条/选 1 还是 2) + ≥2 编号行 → 捕获命中,
    结果挂 clarification_options + final_answer 走「需要您的确认：」;
  - 反例: 同样 ≥2 编号行但**无呈示语义** (纯步骤列举) → 不捕获,
    clarification_options 保持 None (防误杀: 步骤清单不等于决策呈示)。

旧代码 (原始 JSON 记账) 下正例会失败: parse_numbered_options 对 JSON 壳
解析出 0 条编号行 → 捕获不命中 → 断言挂。这就是本守卫要钉的链路。
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.engine.llm_backend import _StreamReply
from core.multi_agent_v2.agents.react_core import run_react


# 与 decision_points.txt 契约的 ✅ 样例同形态: 每条自含 做什么/怎么做/差异
_PRESENTING_TEXT = (
    "这个需求有两条可执行路径，挑一条我就开工：\n"
    "1. 方案A：纯 Python 标准库 http.server（零依赖、今天能跑；缺点是不持久化）\n"
    "2. 方案B：Flask + SQLite（多装一个包；持久化、适合长期用；与 A 的差异是引入依赖）\n"
    "选 1 还是 2？"
)
# 反例: ≥2 编号行但纯步骤列举, 无呈示动词/方案词
_STEPS_TEXT = (
    "我按这个顺序做：\n"
    "1. 先读 README 了解项目结构\n"
    "2. 再写测试骨架\n"
    "3. 最后跑一遍验证\n"
    "现在开始执行第一步。"
)


def _json_reply(text: str) -> str:
    """生产 chat_stream_compat 形态: OpenAI 风格 JSON, 真实换行被转义成 \\n。"""
    return json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": text, "tool_calls": []}}],
         "model": "mock", "usage": {"prompt_tokens": 10, "completion_tokens": 10}},
        ensure_ascii=False,
    )


class _MinimalRegistry:
    """只提供 run_react 需要的最小工具面（同 test_regress_no_tool_call_breaks_step_loop）。"""

    async def get_tools_for_task(self, *args, **kwargs):
        return []


def _make_router(first_reply: str) -> MagicMock:
    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    router.get_model.return_value = "mock"

    async def _stream_compat(messages, **kwargs):
        return _StreamReply(first_reply)

    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    router.chat = AsyncMock(return_value=first_reply)
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")
    return router


# 非产出型任务措辞: 不含 写/创建/生成/报告 类动词 → 完成门直接放行,
# 不引入「零交付拒收」对断言的干扰 (守卫只钉弹窗数据通道这一条链)。
_TASK = "帮我选一个做 todo 小服务的方案，标准库 http.server 还是 Flask，说清差异"


@pytest.mark.asyncio
async def test_json_wrapped_presentation_options_reach_popup_channel():
    """正例: JSON 壳里的呈示文本 unpack 后必须被捕获 → 结果挂 clarification_options。"""
    router = _make_router(_json_reply(_PRESENTING_TEXT))
    with patch(
        "core.engine.llm_backend.get_llm_router", return_value=router
    ), patch(
        "core.multi_agent_v2.tools.tool_registry.get_tool_registry",
        return_value=_MinimalRegistry(),
    ), patch(
        "core.multi_agent_v2.agents.react_core.ReActCoreMiddleware.on_start",
        new=AsyncMock(),
    ):
        result = await run_react(_TASK, max_rounds=2)

    opts = result.get("clarification_options")
    assert opts is not None, (
        "JSON 包裹的方案呈示文本没到达弹窗数据通道 — "
        f"exit_reason={result.get('exit_reason')}, diagnostic={result.get('diagnostic')!r}"
    )
    assert len(opts) >= 2, f"编号方案解析不全: {opts!r}"
    # 选项是 {label, description} dict (parse_numbered_options 产物) — 拼全文再查
    _opt_texts = [
        "".join(str(o.get(k, "")) for k in ("label", "description")) if isinstance(o, dict) else str(o)
        for o in opts
    ]
    assert any("方案A" in t for t in _opt_texts), f"方案A 缺失: {opts!r}"
    assert any("方案B" in t for t in _opt_texts), f"方案B 缺失: {opts!r}"
    # 弹窗标题 = 首个编号行之前的文字
    assert "挑一条" in (result.get("clarification_question") or ""), (
        f"clarification_question 漂移: {result.get('clarification_question')!r}"
    )
    assert str(result.get("answer") or "").startswith("需要您的确认："), (
        f"final_answer 未走确认态包装: {result.get('answer')!r}"
    )


@pytest.mark.asyncio
async def test_steps_list_without_presentation_untouched():
    """反例: 无呈示语义的编号步骤清单不许触发捕获 (误杀防线, 走 live 主循环)。"""
    router = _make_router(_json_reply(_STEPS_TEXT))
    with patch(
        "core.engine.llm_backend.get_llm_router", return_value=router
    ), patch(
        "core.multi_agent_v2.tools.tool_registry.get_tool_registry",
        return_value=_MinimalRegistry(),
    ), patch(
        "core.multi_agent_v2.agents.react_core.ReActCoreMiddleware.on_start",
        new=AsyncMock(),
    ):
        result = await run_react(_TASK, max_rounds=2)

    assert result.get("clarification_options") is None, (
        f"纯步骤列举被误判成方案呈示: {result.get('clarification_options')!r}"
    )
    assert not str(result.get("answer") or "").startswith("需要您的确认：")
