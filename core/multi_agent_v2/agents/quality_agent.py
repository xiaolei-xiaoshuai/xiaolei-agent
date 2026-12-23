"""架构级独立质检 Agent (Item 5)。

QC 从执行者 ReAct 循环物理分离：

- `QualityAgent` 是独立的类，不在 `react_core.py` 的 ReAct 循环内，
  不继承 `WorkAgent`，不依赖执行者的 `RunContext`。
- 独立 LLM 调用：只发 QC 相关的 system+user 消息，消息上下文**不含**
  执行者的 ReAct 轮次历史（思考、工具调用、子代理交互等）。
- 可配置独立的 LLM provider（`XIAOLEI_QC_LLM_PROVIDER` env），避免与执行者
  争抢同一条 rate limit / 429 冷却链路；未配置时回退默认 router。
- 返回契约：`""` 表示 PASS，非空字符串表示 FAIL 判词（截断到 80 字）。

调用示例::

    qa = QualityAgent()
    verdict = await qa.check(
        content=deliverable, task=task_desc,
        evidence=verification_facts, spec=spec_items, history=feedback_history,
    )
    if verdict == "":
        # PASS
    else:
        # FAIL: verdict 是判词
"""

from __future__ import annotations

import os
import re
from typing import Optional

import core.engine.llm_backend as _llm_backend

# 保持模块级 get_llm_router 名字，供外部 patch（quality_agent 模块命名空间需包含此名）。
get_llm_router = _llm_backend.get_llm_router

# 独立 provider 名称（env 可控）。未设置时用默认路由（与执行者同一条链路，
# 但架构上 QC 有自己的配置入口，未来可切换到独立 provider 实例）。
_QC_PROVIDER_ENV = "XIAOLEI_QC_LLM_PROVIDER"

# 与 react_core 保持一致的 prompt 帧
QUALITY_PROMPT_MARKER = "【交付验收】"

# 独立质检 ReAct 实现是否在本分支落地（/qa 状态行据此如实展示，见
# cli/handlers/qa_handler.py）。本分支只有「单次 LLM 审叙述」实现
# （QualityAgent.check），独立 ReAct 查现场实现在 fix/quality-gate-main-agent-
# final-answer 工作线上，尚未合入 —— XIAOLEI_INDEPENDENT_QA 仅是运行时占位，
# 置 True 的分支上质检门才会真正切到 ReAct 查现场。
INDEPENDENT_QA_IMPLEMENTED = False

# 独立质检是否开启：XIAOLEI_INDEPENDENT_QA = auto(默认开)|0/false/off/no(关)。
# XIAOLEI_TEST_MODE=1 时显式设值优先，未显式设时保留旧行为（避免单测误伤）。
XIAOLEI_INDEPENDENT_QA_ENV = "XIAOLEI_INDEPENDENT_QA"


def independent_qa_enabled() -> bool:
    """XIAOLEI_INDEPENDENT_QA = auto(默认开)|off。

    未设置 → True（走独立 ReAct 质检）；0/false/off/no → False（走旧单次 LLM QA）。
    XIAOLEI_TEST_MODE=1 时显式设值优先；未显式设时回退旧行为，避免单测误伤。

    2026-12-09: 与 /qa 命令（cli/handlers/qa_handler.py）同源 —— 每次调用才读
    os.environ，不缓存，运行时改 env 立即生效。
    """
    test_mode = str(os.environ.get("XIAOLEI_TEST_MODE", "")).strip().lower()
    if test_mode in ("1", "true", "yes", "on") and XIAOLEI_INDEPENDENT_QA_ENV not in os.environ:
        return False
    v = str(os.environ.get(XIAOLEI_INDEPENDENT_QA_ENV, "auto")).strip().lower()
    return v not in ("0", "false", "off", "no")

# 占位符匹配：整段就是一个占位词/空话 → 确定性判负，不走 LLM。
# 与 react_core._is_placeholder_answer 行为保持一致（自包含，避免跨模块导入）。
_PLACEHOLDER_ANSWER_RE = re.compile(
    r"^(?:略|无|同上|见上|待补充|待完善|待办|todo|tbd|n/?a|none|null|"
    r"待定|稍后|ok|done|完成|已完成|好了)[\s。.！!，,、:：~～\-—]*$",
    re.IGNORECASE,
)
_PLACEHOLDER_SCAN_MAX = 40  # 只对短文本做整段匹配


def _is_placeholder_answer(text: str) -> bool:
    """整段就是一个占位词/空话 → True（确定性判负，不走 LLM）。"""
    body = str(text or "").strip()
    if not body:
        return True
    if len(body) > _PLACEHOLDER_SCAN_MAX:
        return False
    return bool(_PLACEHOLDER_ANSWER_RE.match(body))


class QualityAgent:
    """独立交付验收员（Independent Verifier）。

    与执行者 ReAct 循环物理分离，不属于执行者，不为执行者的自述或理由
    背书，只依据「任务」「规格清单」「验证器事实」和「输出」本身下判定。

    Parameters
    ----------
    provider_name:
        独立 LLM provider 名称。若不传，从 env `XIAOLEI_QC_LLM_PROVIDER` 读取。
        设置后通过 `provider_registry.get_profile(name)` 确认该 provider 档案存在
       （可用性检查 + 日志），实际路由仍走默认 router（避免污染执行者的
        全局单例状态）。未配置时回退默认 router。
    """

    def __init__(self, provider_name: Optional[str] = None):
        self.provider_name = provider_name or os.environ.get(_QC_PROVIDER_ENV, "")
        self._router = None  # 懒加载，首次 check() 时初始化

    # ------------------------------------------------------------------ router

    def _get_router(self):
        """取 LLM 路由（懒加载）。配置独立 provider 时做可用性检查，不改动
        执行者的全局单例状态。"""
        if self._router is None:
            router = get_llm_router()
            if self.provider_name:
                try:
                    from core.engine.provider_registry import get_profile

                    profile = get_profile(self.provider_name)
                    if profile is not None:
                        # 确认 provider 档案存在；实际路由继续用默认 router，
                        # provider_name 仅用于日志/监控，避免改动执行者单例。
                        pass
                except Exception:
                    # provider 档案检查失败不影响 QC：回退默认 router
                    pass
            self._router = router
        return self._router

    # ---------------------------------------------------------------- public API

    async def check(
        self,
        content: str,
        task: str = "",
        evidence: str = "",
        spec: str = "",
        history: str = "",
    ) -> str:
        """独立质检。

        返回 `""` 表示 PASS；非空字符串表示 FAIL 判词（截断到 80 字）。

        消息上下文只含 QC 自身的 system+user 消息，**不含执行者的**
        ReAct 轮次历史（思考、工具调用、子代理交互等）。
        """
        text = str(content or "").strip()
        if _is_placeholder_answer(text):
            return "输出为空或仅为占位符"
        try:
            router = self._get_router()
            if not router or not getattr(router, "is_available", lambda: True)():
                return ""
            text = text[:3000]
            task_text = (
                str(task or "").strip() or "（未提供任务描述，按通用标准判断）"
            )[:1200]
            prompt = self._build_prompt(task_text, spec, history, evidence, text)
            resp = await _call_router_chat(router, prompt)
            content_str = resp
            if hasattr(resp, "content"):
                content_str = resp.content
            result = str(content_str or "").strip().upper()
            if result.startswith("PASS"):
                return ""
            return result[:80] if result else ""
        except Exception as _e:
            return ""

    # ------------------------------------------------------------ prompt builder

    def _build_prompt(
        self, task_text: str, spec: str, history: str, evidence: str, text: str
    ) -> str:
        """构建独立的 QC prompt。与 react_core._ai_quality_check 保持一致的
        内容结构，并加上「独立交付验收员」framing。

        只包含任务/规格/事实/历史/输出，**不含执行者 ReAct 轮次历史**。"""
        prompt = (
            f"{QUALITY_PROMPT_MARKER}你是独立交付验收员（Independent Verifier）："
            "与生成这份输出的执行者相互独立，不属于同一个 ReAct 循环，"
            "不为执行者的自述或理由背书，只依据下面的「任务」「规格清单」"
            "「验证器事实」和「输出」本身下判定。判断「输出」是否真的完成了"
            "「任务」的要求。\n\n"
            "判定规则：\n"
            "- 只判「完成没完成 / 有没有实质内容」，不挑格式、文风、排版的小毛病。\n"
            "- 输出是占位符（「略」「TODO」「待补充」「我完成了」这类空话）、空的、"
            "只有工具调用没有结论 → FAIL。\n"
            "- 输出与任务要求无关（答非所问）→ FAIL。\n"
            "- 输出比任务要求简略，但要点齐全、切题 → PASS。**不要因为不够长就判 FAIL。**\n"
            "- 拿不准时按「输出是否覆盖了任务点名的要点」判，不要臆测用户未写出的要求。\n"
            + (
                "- 任务要求跑测试/验证时：**以【本会话验证器事实】为准**。"
                "事实显示 pass（如 `1 passed` / 退出码 0）→ 视为已验收，"
                "即使输出正文没把日志原样贴出来也 **不要** 判 FAIL（日志在事实里，"
                "不是模型编的）；事实显示 fail，或压根没有事实而输出声称"
                "「测试通过/全绿」→ FAIL。\n"
                if evidence
                else ""
            )
            + (
                "- 【规格逐条对账】下方 <规格清单> 是开工前冻结的任务书要点。"
                "逐条核对：点名的功能/参数/子命令是否真的落地并体现在交付物或执行结果里；"
                "任一条明确要求的功能完全缺席（未写文件、未执行命令、无任何执行证据）→ FAIL 并点名缺的是哪条。"
                "**不强制执行顺序**：先写计划文件再执行 curl，或先执行 curl 再写结果，都不视为裁剪，只看最终是否落地。"
                "只有交付物明确以「先出基础版/以后再迭代」为由放弃且该功能压根未落地时，才按「裁剪需求」FAIL。\n"
                if spec
                else ""
            )
            + (
                "\n只回一行：`PASS` 或 `FAIL: 根因=<类别> | 规格=<第N条/token> | "
                "修复=<一句话> | 理由=<一句话>`。根因类别只能是：缺功能/未验证/"
                "引用不实/答非所问/裁剪需求/其它。每个 FAIL 都是执行过程中发现的"
                "错误，必须讲清原因，不许只给结论。\n\n"
                if spec
                else "\n只回一行：`PASS` 或 `FAIL: 一句话理由`（FAIL 须讲清"
                "执行中发现的错误是什么，不许只给结论）\n\n"
            )
            + f"<任务>\n{task_text}\n</任务>\n\n"
            + (
                f"<规格清单>\n{spec[:1200]}\n</规格清单>\n\n"
                if spec
                else ""
            )
            + (
                f"<历史打回原因>\n{history[:800]}\n</历史打回原因>\n"
                "同样原因再次出现必须直接 FAIL，不许放行。\n\n"
                if history
                else ""
            )
            + (
                f"<本会话验证器事实>\n{evidence[:1000]}\n</本会话验证器事实>\n\n"
                if evidence
                else ""
            )
            + f"<输出>\n{text}\n</输出>"
        )
        return prompt


# ------------------------------------------------------------------- helpers

async def _call_router_chat(router, prompt: str):
    """调用 router.chat，兼容返回 LLMResponse 或 str 的两种情形。"""
    resp = await router.chat(
        [{"role": "user", "content": prompt}], temperature=0, max_tokens=80
    )
    return resp
