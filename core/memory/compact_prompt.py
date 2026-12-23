"""Compaction prompt templates — mirror of prompt.ts.

V1→V2: V1 压缩提示词模板。由 L3LLMCompaction (l3_llm_compaction.py) 使用，
  通过 ContextCompactor → ContextBudgetManager 间接被 V2 调用。
  包含 9-section analysis + summary 格式的完整 prompt 结构。

保留原因: L3 层必需。V2 的 _COMPACTION_SYSTEM_PROMPT 是独立于 V1 的一套简化
  prompt（仅用于 tool_results 摘要），不覆盖 L3 的 9-section 格式。

Ponytail: 1:1 translation from prompt.ts, no simplification (this is the exact
prompt structure Claude Code uses, changing it risks summary quality drift).
"""

NO_TOOLS_PREAMBLE = (
    "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\n"
    "- Do NOT use Read, Bash, Grep, Glob, Edit, Write, or ANY other tool.\n"
    "- You already have all the context you need in the conversation above.\n"
    "- Tool calls will be REJECTED and will waste your only turn — you will fail the task.\n"
    "- Your entire response must be plain text.\n\n"
)

NO_TOOLS_TRAILER = (
    "\n\nREMINDER: Do NOT call any tools. Respond with plain text only. "
    "Tool calls will be rejected and you will fail the task."
)

# 极简自由风格 (仿 OpenCode summarizer.go): 不强制段数, 给"关注点"让 LLM 自由组织。
# 保留 2 个不可丢的锚点 (对标 Hermes 锚点抽取 + 保用户原话):
#   - 关注点 #1 "用户原始请求逐字" — 防纯自由摘要丢用户意图
#   - 关注点 #5 "在途未完成待办" — 防压缩后 LLM 重做已完成项 / 漏掉未竟任务
# 极简自由风格, 对齐 OpenCode summarizer.go: 只给"关注点"让 LLM 自由组织,
# 不设字数硬数字 (OpenCode 原文只有 "detailed but concise" 软引导, 无 300 字限制)。
# 保留 2 个加固约束 (OpenCode 未明说但工程上有价值): 别重做已完成 + 路径/报错要准防幻觉。
BASE_COMPACT_PROMPT = (
    "你是对话摘要助手。任务：把上面的对话压缩成一份『接续备忘』, "
    "让模型读完能无缝接着干活, 不重做已完成的部分。\n\n"
    "重点关注 (按重要性, 自由组织, 不强制段数, 但必须覆盖):\n"
    "1. 用户到底要什么 — 原始请求逐字保留 (这是最重要的锚点)\n"
    "2. 已经做了什么 — 读了啥/写了啥/跑了啥, 带具体文件路径\n"
    "3. 现在卡在哪 — 当前状态 + 最近的报错/阻塞\n"
    "4. 下一步该干啥 — 只在已有明确线索时给具体动作; 没有线索就不输出这句\n"
    "5. 在途未完成待办 — 如有, 列出 (已完成的只留一句『已做 X』, 不展开)\n\n"
    "约束:\n"
    "- 信息足够让后续无缝接续即可, 简洁不堆砌, 不强制字数\n"
    "- 已完成的别重做, 不臆测用户没说过的意图\n"
    "- 文件路径/命令/报错原文要准, 不靠记忆编造\n"
)

# PARTIAL (direction="from"): 只总结"近期消息", 前面保留不动
# 极简自由风格, 范围限定在近期, 关注点同 BASE 但强调"只覆盖近期段"。
PARTIAL_COMPACT_PROMPT = (
    "你是对话摘要助手。任务：只总结【近期消息】(前面保留部分不要重复), "
    "压缩成一份『接续备忘』, 让模型读完能接着干活。\n\n"
    "重点关注 (按重要性, 自由组织, 不强制段数, 但必须覆盖):\n"
    "1. 用户原始请求逐字保留 (如果近期段有新请求, 重点记新请求)\n"
    "2. 近期做了什么 — 读了啥/写了啥/跑了啥, 带具体文件路径\n"
    "3. 现在卡在哪 — 当前状态 + 最近的报错/阻塞\n"
    "4. 下一步该干啥 — 只在已有明确线索时给具体动作; 没有线索就不输出这句\n"
    "5. 在途未完成待办 — 已完成的只留一句『已做 X』, 不展开\n\n"
    "约束:\n"
    "- 前面保留部分已在上下文里, 别重复总结, 只补近期增量\n"
    "- 信息足够接续即可, 简洁不堆砌, 不强制字数\n"
    "- 已完成的别重做, 不臆测用户没说过的意图\n"
    "- 文件路径/命令/报错原文要准, 不靠记忆编造\n"
)

# PARTIAL (direction="up_to"): 这是接续前段, 后面还有新消息
# 极简自由风格, 强调"后续还有新消息, 别把话头说完"。
PARTIAL_COMPACT_UP_TO_PROMPT = (
    "你是对话摘要助手。任务：把这段对话压缩成『接续备忘』, "
    "这段是前面, 后面还有新消息(你看不到), 摘要要让读后续的人接得上。\n\n"
    "重点关注 (按重要性, 自由组织, 不强制段数, 但必须覆盖):\n"
    "1. 用户原始请求逐字保留\n"
    "2. 这段里做了什么 — 读了啥/写了啥/跑了啥, 带具体文件路径\n"
    "3. 做到哪一步了 (给后续消息留个干净的接点)\n"
    "4. 在途未完成待办 — 已完成的只留一句『已做 X』, 不展开\n\n"
    "约束:\n"
    "- 别把话说完 — 后面还有新消息会基于这段继续, 摘要只到『接点』为止\n"
    "- 信息足够接续即可, 简洁不堆砌, 不强制字数\n"
    "- 文件路径/命令/报错原文要准, 不靠记忆编造\n"
)

def get_compact_prompt(custom_instructions: str | None = None) -> str:
    prompt = NO_TOOLS_PREAMBLE + BASE_COMPACT_PROMPT
    if custom_instructions and custom_instructions.strip():
        prompt += f"\n\nAdditional Instructions:\n{custom_instructions}"
    prompt += NO_TOOLS_TRAILER
    return prompt


def get_partial_compact_prompt(
    custom_instructions: str | None = None,
    direction: str = "from",
) -> str:
    template = PARTIAL_COMPACT_UP_TO_PROMPT if direction == "up_to" else PARTIAL_COMPACT_PROMPT
    prompt = NO_TOOLS_PREAMBLE + template
    if custom_instructions and custom_instructions.strip():
        prompt += f"\n\nAdditional Instructions:\n{custom_instructions}"
    prompt += NO_TOOLS_TRAILER
    return prompt


def format_compact_summary(summary: str) -> str:
    """把 LLM 摘要归一成可注入文本。

    兼容三种形态 (向后兼容旧 9 段 LLM 输出):
      1. 纯文本摘要 (新极简模板) → 原样返回 (只压缩多余空行)
      2. <summary>…</summary> 块 (旧模板) → 剥外壳, 取内文
      3. <analysis>…</analysis> + <summary>…</summary> → 剥 analysis, 取 summary 内文
    """
    import re
    formatted = summary.strip()
    # 情形 3: 剥 <analysis> 整块
    formatted = re.sub(r'<analysis>[\s\S]*?</analysis>', '', formatted).strip()
    # 情形 2: 若有 <summary>…</summary> 块, 取内文
    m = re.search(r'<summary>([\s\S]*?)</summary>', formatted)
    if m:
        inner = m.group(1).strip()
        # 替换原块为内文
        formatted = formatted[:m.start()] + inner + formatted[m.end():]
    # 压缩多余空行
    formatted = re.sub(r'\n{3,}', '\n\n', formatted)
    return formatted.strip()


def get_compact_user_summary_message(
    summary: str,
    suppress_follow_up_questions: bool = False,
    transcript_path: str | None = None,
    recent_messages_preserved: bool = False,
) -> str:
    formatted = format_compact_summary(summary)
    base = (
        "This session is being continued from a previous conversation "
        "that ran out of context. The summary below covers the earlier "
        f"portion of the conversation.\n\n{formatted}"
    )
    if transcript_path:
        base += (
            f"\n\nIf you need specific details from before compaction "
            f"(like exact code snippets, error messages, or content you "
            f"generated), read the full transcript at: {transcript_path}"
        )
    if recent_messages_preserved:
        base += "\n\nRecent messages are preserved verbatim."
    if suppress_follow_up_questions:
        base += (
            "\nContinue the conversation from where it left off without "
            "asking the user any further questions. Resume directly — "
            "do not acknowledge the summary, do not recap what was happening, "
            'do not preface with "I\'ll continue" or similar. Pick up the '
            "last task as if the break never happened."
        )
    return base
