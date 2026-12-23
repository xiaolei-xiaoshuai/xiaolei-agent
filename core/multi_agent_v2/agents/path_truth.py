"""最终答复里的路径纠偏 (2026-10-21)。

## 真实事故

模型交的最终答复把真实路径
`/var/folders/.../tmp.*/xl_demo2/hello.md`
说成了 `/Users/…/xl_demo2/hello.md` —— 模型按"macOS 家目录长这样"
脑补了路径开头，用户照着找必然落空。

## 修法（只修"可查证"的，不瞎猜）

扫最终答复里的 `/Users/...`、`/home/...`、`/root/...` 绝对路径 token：
- 本机**存在** → 不动（人家说的是真路径）；
- 不存在、但 **basename 与本会话真实写过的文件同名** → 原位替换成
  真实绝对路径（会话账目里有 ground truth，不算瞎改）；
- 不存在且账目里没有同名 → 不动不噪（没法确证是幻觉，标注反而打扰）。

不改 tool 调用参数的路径纠偏（那是 tool_registry 的另一套，见
test_regress_tool_path_halluc_correction.py）——这里只管最终答复文本。
"""

import logging
import os
import re
from typing import List

logger = logging.getLogger(__name__)

# 本机风格绝对路径 token: 开头必须是这三个前缀之一 (裸 ~ 是模型环境语义, 不算幻觉)
_HALLUC_PATH_RE = re.compile(
    r"(?<![\w/~])(/(?:Users|home|root)/(?:[\w\u4e00-\u9fff.\- ]+/)*[\w\u4e00-\u9fff.\-]+)"
)
_MAX_TOKENS = 8  # 单答复最多处理几个 token, 防长文慢扫


def _session_written_paths(ctx) -> List[str]:
    """本会话真实写过的文件绝对路径 (优先 _written_files, 降级 task_progress)。"""
    raw = list(getattr(ctx, "_written_files", None) or [])
    if not raw:
        tp = getattr(ctx, "task_progress", None)
        if tp is not None:
            raw = [
                c.metadata.get("path")
                for c in getattr(tp, "completed_capabilities", None) or []
                if getattr(c, "kind", "") == "file_written" and c.metadata.get("path")
            ]
    # 降级再降级: tool_results 里成功过的 write_file 参数
    if not raw:
        for r in getattr(ctx, "tool_results", None) or []:
            tc = r.get("tool_call", {})
            if tc.get("name") != "write_file":
                continue
            p = (tc.get("arguments") or {}).get("path") or (tc.get("arguments") or {}).get("filepath")
            if p:
                raw.append(p)
    out: List[str] = []
    for p in raw:
        try:
            _abs = os.path.abspath(os.path.expanduser(str(p)))
        except Exception:
            continue
        if _abs and _abs not in out:
            out.append(_abs)
    return out


def fix_hallucinated_paths(reply_text: str, ctx) -> str:
    """把答复里"不存在但与本会话写过文件同名"的路径原位换成真实路径。"""
    text = reply_text or ""
    candidates = _session_written_paths(ctx)
    if not candidates:
        return text
    by_basename = {}
    for p in candidates:  # 后写的排前 (账目序), 同名取最新
        by_basename.setdefault(os.path.basename(p), p)
    changed = []
    count = 0

    def _sub(m):
        nonlocal count
        token = m.group(1)
        if count >= _MAX_TOKENS or os.path.exists(token):
            return token  # 说的就是真路径 / 处理数到顶 → 不动
        real = by_basename.get(os.path.basename(token))
        if not real:
            return token  # 账目里没有同名文件 → 不确证是幻觉, 不动不噪
        count += 1
        changed.append(f"{token} → {real}")
        return real

    out = _HALLUC_PATH_RE.sub(_sub, text)
    if changed:
        logger.info("答复路径纠偏: %s", "; ".join(changed))
    return out
