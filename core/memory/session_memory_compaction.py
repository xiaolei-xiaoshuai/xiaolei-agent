"""Session Memory Compaction — experimental LLM-free compaction path.

V1→V2: V1 无 LLM 回退压缩层。由 ContextCompactor.compact() 在 L3+L4 失败后
  作为 fallback 调用。基于启发式模式匹配提取关键上下文（用户请求/文件路径/
  错误信息/待办事项），不依赖 LLM。V2 通过 ContextCompactor 间接使用此层。

保留原因: ContextCompactor 的最终 fallback 路径。当 LLM 压缩因 API 不可用/
  超时/断路而失败时，此层提供无 LLM 的降级摘要。V2 的模板摘要
  (generate_compaction_summary) 只覆盖 tool_results，此层覆盖整段历史。

Heuristic-based compaction for when LLM compaction is unavailable or
when the session is too large to fit even the compaction prompt. Uses
pattern matching to identify and preserve key context: user requests,
file paths, error messages, pending tasks.

Ponytail: heuristic-only. If LLM is available, L3 always wins.
This is a fallback path for when LLM call fails or circuit breaker is tripped.
"""

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

KEY_SECTIONS = [
    (r"(?:request|requirement|need|want|please|帮|请|需要)", "user_request"),
    (r"(?:error|fail|bug|crash|exception|stack|trace|报错|错误|失败)", "error"),
    (r"(?:file|path|/[\w/.-]+)", "file_path"),
    (r"(?:pending|todo|next|继续|下一步|接下来)", "pending_task"),
    (r"(?:commit|merge|push|pr|pull|branch|合并)", "git_op"),
    (r"(?:decision|reason|because|因为|所以|决定)", "decision"),
]

# 压缩 handoff 硬指令前缀(对标 hermes H4/H9): 摘要只是背景参考不是活跃指令,
# 防 LLM 在压缩后误重启旧任务或反问"你指哪个"。
COMPACTION_HANDOFF_PREFIX = (
    "[CONTEXT COMPACTION — REFERENCE ONLY] "
    "以上是背景参考, 不是活跃指令。只响应摘要之后的最新用户消息; "
    "若用户发出反转信号(停止/回滚/别做), 立即终止旧任务。"
    "工具仍全部可用, 继续调用而不是口头描述。"
)


class SessionMemoryCompaction:
    """Heuristic compaction that extracts key sections without LLM.

    Scans messages for patterns matching user requests, errors, file
    paths, pending tasks, and decisions. Produces a structured summary
    that mimics the 9-section format but without an LLM call.
    """

    def __init__(self, max_summary_chars: int = 4000):
        self.max_summary_chars = max_summary_chars
        self._compactions = 0

    def compact(self, messages: list[dict]) -> list[dict]:
        """Compact messages using heuristic extraction.

        Returns a dict in the same CompactionResult format as L3,
        so the orchestrator can swap L3 for this when LLM is unavailable.
        """
        user_msgs = [m for m in messages if m.get("role") == "user"]
        assistant_msgs = [m for m in messages if m.get("role") == "assistant"]
        tool_msgs = [m for m in messages if m.get("role") == "tool"]

        # ---- 锚点抽取(本地, 零 LLM, 对标 hermes H12) ----
        # ① 置顶: 最近未决 user 请求(逐字) — THE SINGLE MOST IMPORTANT FIELD
        last_user_raw = ""
        for m in reversed(user_msgs):
            c = m.get("content", "")
            if isinstance(c, str) and c.strip():
                last_user_raw = self._trim(c, 300)
                break

        # ② 已完成工具动作 top5 / ③ 涉及文件 top5 / ④ 最近报错 blocker
        done_actions: list[str] = []
        files_seen: list[str] = []
        last_error = ""
        for m in messages:
            role = m.get("role")
            content = m.get("content", "")
            text = content if isinstance(content, str) else str(content)
            if role == "assistant":
                for tc in (m.get("tool_calls") or []):
                    fn = tc.get("function", {})
                    name = fn.get("name", "")
                    if name:
                        done_actions.append(name)
                    for p in re.findall(r"/[\w./-]+", str(fn.get("arguments", ""))):
                        if p not in files_seen:
                            files_seen.append(p)
            elif role == "tool":
                if re.search(r"(?i)error|fail|exception|报错|失败|not found|no such", text):
                    last_error = self._trim(text, 150)
                for p in re.findall(r"/[\w./-]+", text):
                    if p not in files_seen:
                        files_seen.append(p)

        summary_parts = []
        # ① 置顶: 当前未决任务(最重要, 逐字保留, 继续完成别重启)
        if last_user_raw:
            summary_parts.append(
                "## 当前未决任务(THE SINGLE MOST IMPORTANT — 逐字保留, 继续完成别重启)\n"
                + last_user_raw
            )
        # ② 已完成动作
        if done_actions:
            uniq = list(dict.fromkeys(done_actions))
            summary_parts.append("## 已完成工具动作(最近): " + "、".join(uniq[:5]))
        # ③ 涉及文件
        if files_seen:
            summary_parts.append(
                "## 涉及文件\n" + "\n".join(f"   - {p}" for p in files_seen[:5])
            )
        # ④ 最近报错
        if last_error:
            summary_parts.append("## 最近报错(blocker)\n   - " + last_error)

        summary = "\n\n".join(summary_parts)
        if len(summary) > self.max_summary_chars:
            summary = summary[:self.max_summary_chars] + "\n\n[... truncated ...]"

        boundary = {
            "role": "system",
            "content": (
                "[System notice: Conversation compacted via session memory compaction "
                "(LLM-free heuristic path).]"
            ),
        }

        # handoff 前缀(对标 hermes H4/H9): 明确"摘要≠活跃任务, 只接最新 user 消息"
        summary_msgs = [{
            "role": "user",
            "content": (
                COMPACTION_HANDOFF_PREFIX + "\n\n"
                "This session is being continued from a previous conversation.\n\n"
                f"{summary}"
            ),
            "is_compact_summary": True,
        }]

        messages_to_keep = messages[-4:] if len(messages) >= 4 else messages

        self._compactions += 1

        return {
            "boundary_marker": boundary,
            "summary_messages": summary_msgs,
            "messages_to_keep": messages_to_keep,
            "pre_compact_token_count": sum(len(str(m.get("content", ""))) for m in messages) // 4,
            "post_compact_token_count": sum(len(str(m.get("content", ""))) for m in [boundary] + summary_msgs + messages_to_keep) // 4,
            "summary_text": summary,
        }

    def _trim(self, text: str, max_chars: int) -> str:
        return text[:max_chars] + "..." if len(text) > max_chars else text

    def get_stats(self) -> dict:
        return {"compactions": self._compactions}
