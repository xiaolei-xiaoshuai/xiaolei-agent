"""低意图输入门槛 (2026-10-17 缺陷3): 纯问候/确认不进完整 ReAct。

根因 (baidu + "你好" 真实日志): 用户发 "你好"/"ok" 也被拉进 10 轮工具循环 +
工作主题记忆注入 (agent_notes 被采集主题饱和) → agent 拿 "你好" 去 ls/读目录,
答非所问。这里只做**整串严格匹配**: 纯问候/确认放行, 任何带任务动词/路径/URL/
多句的输入一律 fail-open 走正常链路。

注意: "继续/resume" 类词刻意不在表里 — 那是 goal 续接触发语 (继续上次任务),
必须走正常 ReAct。
"""

import re

# 整串匹配 (允许尾随标点/空白)。IGNORECASE 覆盖 hi/hello/ok。
_LOW_INTENT_RE = re.compile(
    r"^\s*"
    r"(你好|您好|哈喽|嗨|hi|hello|hey|早上好|上午好|中午好|下午好|晚上好|早安|晚安"
    r"|在吗|在么|在不在|还在吗"
    r"|谢谢|多谢|感谢|辛苦了"
    r"|好的|好|嗯+|ok|okay|收到|明白|了解|可以|行|是的|对|？|\?)"
    r"\s*[!！。.\?？~～,，]*\s*$",
    re.IGNORECASE,
)


def is_low_intent_input(text: str) -> bool:
    """纯问候/确认输入 → True。fail-open: 长输入与任何任务字样 → False。"""
    if not text:
        return False
    t = str(text).strip()
    if len(t) > 20:
        return False
    return bool(_LOW_INTENT_RE.fullmatch(t))


def low_intent_reply(text: str) -> str:
    """确定性 ACK 回复 — 零 LLM 成本、零工具循环、零记忆注入。"""
    t = (text or "").strip().lower()
    if any(w in t for w in ("谢谢", "多谢", "感谢", "辛苦")):
        return "不客气！需要我做什么任务的话直接说就行（写代码 / 查资料 / 出报告，我会用工具帮你做完并交付）。"
    return "你好！有什么可以帮你的吗？直接一句话描述任务就行（写代码 / 查资料 / 出报告，我会用工具帮你做完并交付）。"
