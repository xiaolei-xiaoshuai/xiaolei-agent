"""回归守卫: read_file 重复读占位按内容失效 (2026-10-17)。

根因:
  _handle_read_file 的重复读检测 (2026-10-17 缺陷2 会话分桶) 对同文件第 2 次起
  无条件回 "[已读]" 占位 — 不检查文件自上次读取后是否被修改。多 Agent / 长任务
  里指导 MD 可能被其它 agent 或用户更新; 旧占位让 agent 拿着过期规则干活。
  安全去重的前提是"源没变" (与 fetch_url per-session LRU 同原则)。

修复 (tool_registry._handle_read_file):
  首次读存 (mtime_ns, size) 指纹; 再读时指纹变化 → 占位失效, 按首次读处理
  (回最新全文 + 显式"文件已变更"标注), 计数重置。

收据陷阱修复 (2026-10-19, 对齐 OpenCode View "每次都回全文"):
  指纹不变 (内容未变) 的再读不再只回一句 "[已读]" 收据 — 那会让"已忘内容"的
  模型手里没货、只能再读 → 死循环。现改为: 保留 [已读] 标记 **且** 返回真实全文
  ("给了货 + 保留标记")。

守卫目标 (hermetic: tmp_path 文件 + 直接调 handler, 无 LLM):
  1) 内容不变的再读 → 含 "[已读]" 标记 **且** 含文件真实内容 (给了货)
  2) 内容变更 (尺寸变化) 的再读 → 回最新全文, 不带 "[已读]" 标记
  3) 变更标注显式告知"文件自上次读取已变更"
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools.tool_registry import _handle_read_file


async def _read(path, sid="t1"):
    return await _handle_read_file({"path": str(path), "_session_id": sid})


@pytest.mark.asyncio
async def test_unchanged_reread_still_stubbed(tmp_path):
    """内容不变 → 第 2 次读: 保留 [已读] 标记 + 附真实全文 (收据陷阱修复)。

    迁移 (2026-10-19 收据陷阱修复): 旧断言 "占位不应再回全文" 正是死循环病因 —
    模型拿到纯收据、手里没货只能再读。新语义: 标记与内容**同时存在**。
    """
    f = tmp_path / "brief.md"
    f.write_text("规则一\n规则二\n规则三\n")
    r1 = await _read(f)
    assert r1["ok"] and "规则一" in r1["data"]
    r2 = await _read(f)
    assert r2["ok"], "重复读应 ok"
    assert "[已读]" in r2["data"], "内容不变的重复读必须保留 [已读] 标记 (Layer 6a 契约)"
    assert "规则一" in r2["data"], "重复读必须附真实全文 (不再只给收据)"


@pytest.mark.asyncio
async def test_changed_content_invalidates_stub(tmp_path):
    """内容变更 → 占位失效, 回最新全文 (旧实现回旧占位, agent 拿过期规则)。"""
    f = tmp_path / "brief.md"
    f.write_text("v1 短")
    r1 = await _read(f)
    assert "v1 短" in r1["data"]

    # 模拟另一 agent / 用户更新指导文档 (内容+尺寸变化 → 指纹变化)
    f.write_text("v2 " + "新规则 " * 50)
    r2 = await _read(f)
    text = str(r2["data"])
    assert "新规则" in text, "内容变更后必须回最新全文 (旧实现: 回旧占位)"
    assert "[已读]" not in text


@pytest.mark.asyncio
async def test_changed_content_marked(tmp_path):
    """变更后再读必须显式告知"文件自上次读取已变更" — agent 知道要重新核对。"""
    f = tmp_path / "brief.md"
    f.write_text("v1 短")
    await _read(f)
    f.write_text("v2 " + "新规则 " * 50)
    text = str((await _read(f))["data"])
    assert "已变更" in text, "内容变化时应带显式变更标注"
