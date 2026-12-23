# core/memory/fact_extractor.py
"""事实提取器 — 从对话中自动提取用户事实/偏好"""

import asyncio
import json
import logging
import re
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# ── Hermes 写入门控: 只让"高信号事实"进笔记本, 过程/临时态/工具流水拦在门外 ─
# 小雷版此前 fact_extractor 提完直接写 user_profile + vector, 没有任何"什么该记"
# 的筛选 —— 任务进度、临时指令、工具输出都会沉淀成"废物记忆"。
# 仿 hermes MEMORY_SCHEMA 的 SKIP 原则, 加正则门控(不依赖 LLM, 写入路径不阻塞)。
_TRIVIAL_FACT_PATTERNS = re.compile(
    r"(?i)^(帮我|请|麻烦|能不能|能否|查一下|看一下|看下|搜索|帮我查)"
    r"|^(今天|现在|刚才|刚才是)的?(天气|时间|日期|股价|汇率)"
    r"|任务进度|TODO|待办|临时|一次性指令"
    r"|exit_code|tool_call|\[tool:|stderr|stdout"
    r"|已?完成|已?解决|已?修复"
)


def _is_trivial_fact(fact: Dict) -> bool:
    """写入门控: 过滤过程性/临时态/工具流水, 只留高信号事实。

    阶段 2: 按 scope 分流 —— user 侧(name/fact/preference)走原有门控,
    agent 侧(experience/insight/pitfall)放行(它们是认知, 不是过程流水)。
    """
    content = (fact.get("content") or "").strip()
    if not content:
        return True
    scope = fact.get("scope", "user")
    if scope == "agent":
        # agent 认知类: 只拦"工具流水原文"(带 [工具执行:] / exit_code 的原始 dump)
        # 允许提炼后的经验/洞察/教训, 拦没提炼的流水
        return bool(re.search(r"(?i)^\[工具执行|^exit_code:|^\s*stdout|^stderr", content))
    # user 侧: 原有门控
    if len(content) > 120:
        return True  # 长 dump 不进事实层
    if _TRIVIAL_FACT_PATTERNS.search(content):
        return True
    return False


EXTRACTION_PROMPT = """分析以下对话，提取两类信息：
A. 关于用户本人的事实（scope=user）
B. 本轮执行中 agent 自己学到的认知（scope=agent）

规则：
1. 用户侧（scope=user）：姓名、职业、地点、偏好、习惯等
   - 类型: name / fact / preference
   - 跳过任务进度、一次性指令
   - 「我喜欢/我不喜欢/我偏好/我习惯」必须提取
2. Agent 侧（scope=agent）：本轮工具执行中发现的经验、洞察、教训
   - experience: 什么方法有效（如"先 git log 确认再 commit 有效"）
   - insight: 发现的规律（如"该模型 429 限流严重"）
   - pitfall: 踩过的坑（如"shell_guard 漏检 /tmp 路径"）
   - 必须提炼成一句话结论, 不记录原始工具流水/exit_code

输出 JSON 数组，每项格式：
{{"scope": "user|agent", "type": "name|fact|preference|experience|insight|pitfall", "content": "简洁的陈述句", "confidence": 0.0-1.0}}

示例：
用户: 我叫小雷，是个程序员
[{{"scope":"user","type":"name","content":"用户姓名是小雷","confidence":0.95}},
 {{"scope":"user","type":"fact","content":"用户是程序员","confidence":0.9}}]

用户: 帮我写个爬虫, 结果被 429 限流了, 加个延迟才成功
[{{"scope":"agent","type":"pitfall","content":"该爬虫目标站点 429 限流, 需加请求延迟","confidence":0.85}},
 {{"scope":"agent","type":"experience","content":"请求被限流时加延迟重试有效","confidence":0.8}}]

用户: 今天天气怎么样
[]

用户: 我喜欢用 VS Code
[{{"scope":"user","type":"preference","content":"用户偏好使用 VS Code 编辑器","confidence":0.9}}]

用户: 帮我查一下北京到上海的高铁
[]

---

对话历史:
{conversation}

最新消息:
{message}

只输出 JSON 数组，不要其他内容。"""


class FactExtractor:
    """从对话中提取用户事实"""

    def __init__(self):
        self._llm = None

    @property
    def llm(self):
        if self._llm is None:
            try:
                from core.engine.llm_backend import get_llm_router
                self._llm = get_llm_router()
            except Exception:
                return None
        return self._llm

    async def extract(
        self,
        message: str,
        conversation_history: str = "",
    ) -> List[Dict]:
        if not self.llm:
            return []

        prompt = EXTRACTION_PROMPT.format(
            conversation=conversation_history or "(无历史对话)",
            message=message,
        )

        try:
            resp = await asyncio.wait_for(
                self.llm.simple_chat(
                    user_message=prompt,
                    system_prompt="你是一个精准的信息提取器。只输出 JSON。",
                    temperature=0.1,
                ),
                timeout=10,
            )
            if not resp:
                return []

            text = resp.strip() if isinstance(resp, str) else str(resp).strip()
            text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            parsed = json.loads(text)
            if isinstance(parsed, list):
                # Hermes 写入门控: 过滤过程/临时态/工具流水, 只留高信号事实
                return [item for item in parsed
                        if item.get("confidence", 0) >= 0.6
                        and not _is_trivial_fact(item)]
            return []
        except asyncio.TimeoutError:
            logger.debug("事实提取: LLM 超时")
        except json.JSONDecodeError:
            logger.debug("事实提取: LLM 返回非 JSON")
        except Exception as e:
            logger.debug("事实提取失败: %s", e)
        return []


_extractor: Optional[FactExtractor] = None


def get_fact_extractor() -> FactExtractor:
    global _extractor
    if _extractor is None:
        _extractor = FactExtractor()
    return _extractor
