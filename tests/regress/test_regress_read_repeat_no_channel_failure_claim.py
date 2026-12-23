"""回归守卫: 重复读第 3 次的"不再附正文"占位, 不许被模型泛化成"工具通道故障"。

## 现场 (oil-pipe session 900de45f, 2026-12-18)

agent 反复声称"所有工具回执都被压成成功、看不到正文"，但它读新文件
(STARTUP.md 103 行 / package.json / 端口探测) 时都拿到了正文。根因是
`tool_registry.py:4362` 的回执字面量:

    "[已确认] ... 内容未变化, 本次**不再附正文**。"

续接便签又强制每轮读同一批小文件 (task.md / facts.json ...)，必然命中
"同一段第 >=3 次"分支 → agent 每轮都吃到"不附正文" → 忠实转录 + 错误泛化
成"整个输出通道被吞"。一句省 token 的文案，在续接循环里被放大成全局幻觉。

## 本守卫锁定的契约

回执必须同时满足:
1. 不出现"不再附正文"这种会被泛化成通道故障的绝对化措辞；
2. 明确说明"通道正常 / 本段正文在前文 / 要重看读存档"；
3. 仍保留存档绝对路径 (可恢复)；
4. 2026-12-21 合并 fix/cfp-popup-progress 时语义换防: 主树 2650ba2e (12-20) 已废止
   「第 3 次短路不重附全文」(Layer 6a 靠 `已附全文` 机读标记判无进展读,
   test_regress_repeat_fulltext_not_loop 钉死), 重复读一律附全文 + [已读] 标记;
   本守卫第 4 条由「仍短路」迁移为「仍附全文 + [已读] 标记」。
"""

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools.tool_registry import _handle_read_file


@pytest.mark.asyncio
async def test_third_repeat_receipt_does_not_claim_channel_failure(tmp_path):
    """同一段第 3 次读: 回执不得说"不再附正文"这类绝对化断语。"""
    f = tmp_path / "task.md"
    f.write_text("# 原任务\n打开项目\n", encoding="utf-8")
    sid = "repeat-receipt-wording-sid"

    for _ in range(3):
        result = await _handle_read_file({"path": str(f), "_session_id": sid})
    data = result.get("data", "")

    assert result["ok"], result
    assert "不再附正文" not in data, (
        f"回执出现会被泛化成通道故障的绝对化措辞: {data[:200]!r}")
    assert "工具通道正常" in data or "通道正常" in data, (
        f"回执未声明工具通道正常, 模型无法区分'本段去重'与'全局丢输出': {data[:200]!r}")


@pytest.mark.asyncio
async def test_third_repeat_receipt_points_to_archive_and_attaches_full_text(tmp_path):
    """修文案不得破坏: 存档路径仍在 + 第 3 次同样附全文。

    2026-12-21 语义换防 (合并 fix/cfp-popup-progress 时): 原断言「仍短路不重附
    全文 (省 token 不回归)」被主树 2650ba2e 的「一律附全文 + [已读] 标记」废止,
    本例迁移为反向钉死: 第 3 次读必须附真实正文, 防省 token 短路语义悄悄回来。
    """
    f = tmp_path / "task.md"
    f.write_text("BODY_TOKEN_xyz\n", encoding="utf-8")
    sid = "repeat-receipt-archive-sid"

    for _ in range(3):
        result = await _handle_read_file({"path": str(f), "_session_id": sid})
    data = result.get("data", "")

    assert "完整文件已存档" in data, f"存档路径丢失: {data[:200]!r}"
    assert "BODY_TOKEN_xyz" in data, (
        f"第 3 次重复读未附全文: 短路扣货语义回来了 (2650ba2e 已废止): {data[:200]!r}")
    assert "[已读]" in data, f"第 3 次应带 [已读] 标记: {data[:200]!r}"
