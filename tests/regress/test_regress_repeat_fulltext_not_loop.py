"""回归守卫: "重复读但给了全文" 不算无进展读, 不许硬杀 (2026-10-20 三轮回测).

## 现场 (xl_deerflow8.log, 23:42)

```
23:42:41 LOOP_CHECK: read_file 'README.md' no-progress count=5, paths={..., 'README.md': 5, ...}
23:42:57 Subagent [e26c646a9c61] middleware_kill_plan 硬杀, 保留 partial rounds=1 files_read=8
```

这个子代理**没有空转**：它读了 9 个不同路径（README / backend/.../runtime/__init__.py /
agents/__init__.py / frontend/package.json / gateway ...），断点也保住了 8 条。
它只是反复重读 README —— 因为上下文压缩把正文撕掉了，它必须重读。

## 根因: 工具层与中间件的口径错位

- 2026-10-19 修"收据陷阱"后，`_handle_read_file` 的重复读**每次都返回完整正文**，
  只是前缀里保留 `[已读]` 标记；
- 但 `middlewares.LoopDetectionMiddleware` Layer 6a 仍按**旧语义**判定：
  `if "[已读]" in 结果: 无进展 +1` → 攒到 5 就 `middleware_kill_plan` 硬杀。

结果：模型**手里有货**（每次都给全文），却被当成死循环打死。

## 修法

1. 工具层给机器可读信号：重复读/缓存命中的结果里带 `已附全文`；
2. Layer 6a：`[已读]`/`[CACHED]` **且没有 `已附全文`** 才算无进展读
   （真正的"只给收据"场景仍然计数、仍然会硬杀）；
3. 保留一个**软**护栏：同一路径重复拿到全文 5 次 → 只发一句提醒
   （`forced_instructions`），绝不当死循环硬杀 —— 压缩后重读是合法行为。
"""

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware

# 02 现实的两种结果形态 (前者是修复后的真实形态: 标记 + 附全文)
REPEAT_WITH_FULLTEXT = (
    "[已读] 'README.md' 内容未变化（第 3 次读取，已附全文），下方为完整内容。"
    "无需再读此文件 — 请基于下方内容推进：\n# DeerFlow\n这是一个真实正文 ..."
)
BARE_RECEIPT = "[已读] 'README.md' 内容已在上下文中（已读 3 次）。"


def _ctx():
    ctx = RunContext("分析项目并返回报告")
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    return ctx


def _pending(path):
    return [{"function": {"name": "read_file",
                          "arguments": json.dumps({"path": str(path)})}}]


def _result(path, text):
    return {"tool_call": {"name": "read_file", "arguments": {"path": str(path)}},
            "success": True, "result": text, "quality": "ok"}


@pytest.mark.asyncio
async def test_repeat_reads_with_fulltext_not_hard_killed(tmp_path):
    """重复读但每次都附全文 (压缩后补偿) → 读 8 次也不许硬杀。"""
    p = tmp_path / "README.md"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    hook = None
    for _ in range(8):
        ctx._pending_tool_calls = _pending(p)
        hook = await mw.on_plan_check(ctx)
        assert not ctx.interrupted, f"重复读附全文被硬杀: {ctx.last_error!r}"
        ctx.tool_results.append(_result(p, REPEAT_WITH_FULLTEXT))
        ctx._pending_tool_calls = []
    assert hook is None or hook.jump_to != "end"


@pytest.mark.asyncio
async def test_bare_receipts_still_hard_killed(tmp_path):
    """真正的空转 (只回收据、没给内容) 仍然必须被杀 —— 反循环语义不回归。"""
    p = tmp_path / "README.md"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    killed = False
    for _ in range(8):
        ctx._pending_tool_calls = _pending(p)
        hook = await mw.on_plan_check(ctx)
        if ctx.interrupted:
            killed = True
            break
        ctx.tool_results.append(_result(p, BARE_RECEIPT))
        ctx._pending_tool_calls = []
    assert killed, "只给收据的死循环必须仍被硬杀 (反循环语义丢失)"


@pytest.mark.asyncio
async def test_soft_nudge_after_5_fulltext_repeats(tmp_path):
    """重复供全文只做软提醒 (第 5 次), 不拦执行。"""
    p = tmp_path / "README.md"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    # 每条结果要在**下一轮** on_plan_check 才入账 → 想攒到 5 次需 6 轮扫描
    for _ in range(7):
        ctx._pending_tool_calls = _pending(p)
        await mw.on_plan_check(ctx)
        ctx.tool_results.append(_result(p, REPEAT_WITH_FULLTEXT))
        ctx._pending_tool_calls = []
    msgs = " ".join(str(w) for w in ctx.warnings)
    forced = ctx.forced_instructions or ""
    assert "5 次" in (msgs + forced) and "不要再读" in (msgs + forced), (
        f"缺少软提醒: warnings={ctx.warnings} forced={forced!r}")
    assert not ctx.interrupted


@pytest.mark.asyncio
async def test_tool_layer_marks_fulltext(tmp_path):
    """工具层契约: 重复读结果必须带 `已附全文` 机器可读标记。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_read_file

    f = tmp_path / "a.md"
    f.write_text("BODY_TOKEN_abc\n", encoding="utf-8")
    sid = "fulltext-marker-sid"
    r1 = await _handle_read_file({"path": str(f), "_session_id": sid})
    assert r1["ok"] and "已附全文" not in r1["data"], "首读不该带重复标记"
    r2 = await _handle_read_file({"path": str(f), "_session_id": sid})
    assert r2["ok"]
    assert "[已读]" in r2["data"] and "已附全文" in r2["data"], r2["data"][:120]
    assert "BODY_TOKEN_abc" in r2["data"], "必须附真实全文"
