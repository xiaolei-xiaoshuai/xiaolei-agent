"""L2b: SnipCompact — independent snip of oversized tool results.

V1→V2: V1 压缩层 L2b。由 ContextCompactor 编排，在 V1 pipeline 中作为第六层运行。
  对过大的旧工具结果进行截断（前半部分 + 后四分之一）。V2 ContextBudgetManager
  通过 ContextCompactor 间接调用此层。

保留原因: ContextCompactor 8-layer pipeline 的组成部分。与 V2 entry-level 压缩
  互补：V1 在此层做消息级别截断，V2 做条目级别摘要。

Runs BEFORE CachedMicrocompact (they don't conflict). Snips old tool results
exceeding max_chars by keeping first half + last quarter. This is the original
snip_old_tool_results from clawspring/compaction.py.

Ponytail: direct port, no abstraction. First-half + last-quarter heuristic
is verified by Claude Code production — good enough.
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 2000
DEFAULT_PRESERVE_LAST_N_TURNS = 6

# 方案⑥: 语义段边界 — 切点吸附到最近段落/函数边界, 防 snip 把段落从中间切烂。
# 段落边界: \n\n 前后; 函数/类定义行: 行首 def/class。
import re as _re
_BOUNDARY_MARKERS = _re.compile(r"(?:^|\n)\n|(?:^|\n)def |(?:^|\n)class ")


def _snap_to_boundary(text: str, pos: int, forward: bool) -> int:
    """把字符切点吸附到最近段落边界 (\\n\\n 或 def/class 行)。

    forward=True: 切点向后找 (保留更多前文, 用于 head 切点);
    forward=False: 切点向前找 (保留更多后文, 用于 tail 切点)。
    吸附距离限制 ±200 字符 (太远就放弃吸附, 防切点大幅偏移); 找不到边界返回原 pos。
    """
    if not text:
        return pos
    _lo = max(0, pos - 200)
    _hi = min(len(text), pos + 200)
    best = pos
    best_dist = 201  # 超过 200 就不吸附
    for m in _BOUNDARY_MARKERS.finditer(text, _lo, _hi):
        d = abs(m.start() - pos)
        if d < best_dist:
            best = m.start()
            best_dist = d
    return best


class L2bSnipCompact:
    def __init__(
        self,
        max_chars: int = DEFAULT_MAX_CHARS,
        preserve_last_n_turns: int = DEFAULT_PRESERVE_LAST_N_TURNS,
    ):
        self.max_chars = max_chars
        self.preserve_last_n_turns = preserve_last_n_turns
        self._compactions = 0
        self._trimmed_count = 0
        self._chars_snipped = 0

    def compact(self, messages: list[dict], aggressive: bool = False) -> list[dict]:
        """
        Snip long tool/user messages, keep first_half + last_quarter.

        参数命名说明（注意：与直觉相反）：
        - aggressive=True  → 截断阈值更小（max_chars // 2），**更激进**地缩短
        - aggressive=False → 截断阈值更大（max_chars），**保守**地保留更多内容

        调用方按"想更狠地压缩 → 传 True"理解即可。
        """
        if len(messages) <= self.preserve_last_n_turns:
            return messages

        effective_max = self.max_chars // 2 if aggressive else self.max_chars
        cutoff = max(0, len(messages) - self.preserve_last_n_turns)
        snipped_any = False

        for i in range(cutoff):
            m = messages[i]
            role = m.get("role", "")
            content = m.get("content", "")

            if role != "tool" and not (role == "user" and isinstance(content, str) and len(content) > effective_max):
                continue
            if not isinstance(content, str) or len(content) <= effective_max:
                continue

            # 方案⑥: 切点吸附到最近段落边界 (\n\n 或 def/class 行), 避免把段落/函数从中间切烂。
            # 前 60%+后 25% 比例不变, 边界吸附后可能略偏, 属预期 (语义完整性 > 字符精确)。
            _head_cut = _snap_to_boundary(content, effective_max // 2, forward=True)
            _tail_cut = _snap_to_boundary(content, len(content) - effective_max // 4, forward=False)
            if _tail_cut <= _head_cut:
                _tail_cut = len(content) - effective_max // 4  # 兜底: 吸附后倒挂则回退原比例
            first_half = content[:_head_cut]
            last_quarter = content[_tail_cut:]
            snipped = len(content) - len(first_half) - len(last_quarter)

            m["content"] = (
                f"{first_half}\n"
                f"[... {snipped} chars snipped ...]\n"
                f"{last_quarter}"
            )
            m["_snipped"] = True
            snipped_any = True
            self._trimmed_count += 1
            self._chars_snipped += snipped

        if snipped_any:
            self._compactions += 1

        return messages

    def get_stats(self) -> dict:
        return {
            "compactions": self._compactions,
            "trimmed_count": self._trimmed_count,
            "chars_snipped": self._chars_snipped,
        }
