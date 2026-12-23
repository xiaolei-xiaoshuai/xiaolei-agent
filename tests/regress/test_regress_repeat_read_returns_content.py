"""回归守卫: read_file 重复读"收据陷阱"修复 — 给货 + 保留标记 (OpenCode 哲学)。

根因 (2026-10-19):
  `_handle_read_file` 同文件第 2 次读 (内容未变) 只回一句
  "[已读] ... 不要再读此文件" 的**收据**、**不返回内容**。但模型若已把内容忘了
  (上下文压缩撕掉旧工具结果 / 模型漂移), 手里没货只能再读 → 又拿收据 → 死循环。
  这是两次真实事故的共同底层病因。
参考 OpenCode: View 工具**每次都原样返回全文**, 从不给"你已读过"的收据。

修复 (core/multi_agent_v2/tools/tool_registry.py `_handle_read_file`):
  - 重复读 (内容未变) 不再早退 — 保留 `[已读]` 标记 (middlewares Layer 6a 契约,
    按它判定"无进展读"并计数兜底) **且** 返回真实全文;
  - 缓存命中 `[CACHED]` 同理: 缓存层只登记路径、无内容可取 → 重新读盘回全文 + 保留标记;
  - `[文件已变更]` 分支语义不变 (源真变了 → 回最新全文)。

守卫断言 (hermetic, tmp_path; 无外网/不碰生产目录):
  1. 同文件读两次 (内容未变) → 第 2 次含 `[已读]` **且** 含文件独有内容;
  2. 内容变化后再读 → 含最新全文 + `[文件已变更]` (且不含 `[已读]`);
  3. marker + 内容同时存在 (两者都在同一结果里);
  4. 缓存命中 → 含 `[CACHED]` **且** 含真实内容。
"""

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools.tool_registry import _handle_read_file

pytestmark = pytest.mark.asyncio


async def _read(path, sid="repeat-content-sid"):
    return await _handle_read_file({"path": str(path), "_session_id": sid})


# ── 1 + 3: 重复读 → 标记 + 内容 同时存在 ──────────────────────────────────────
async def test_repeat_read_returns_marker_and_content(tmp_path):
    f = tmp_path / "report.md"
    f.write_text("UNIQUE_BODY_TOKEN_zz9\n第二行内容\n", encoding="utf-8")

    r1 = await _read(f)
    assert r1["ok"] and "UNIQUE_BODY_TOKEN_zz9" in r1["data"]
    assert "[已读]" not in r1["data"], "第 1 次读不应带 [已读] 标记"

    r2 = await _read(f)
    assert r2["ok"], "重复读应 ok"
    # 契约标记 (Layer 6a 判定"无进展读") 必须保留
    assert "[已读]" in r2["data"], "重复读必须保留 [已读] 标记 (Layer 6a 契约)"
    # 收据陷阱修复: 必须同时给出真实全文
    assert "UNIQUE_BODY_TOKEN_zz9" in r2["data"], "重复读必须附真实内容 (不再只给收据)"


# ── 2: 内容变化 → 最新全文 + [文件已变更] ─────────────────────────────────────
async def test_changed_file_returns_latest_content(tmp_path):
    f = tmp_path / "brief.md"
    f.write_text("v1 老规则", encoding="utf-8")
    await _read(f)

    # 内容 + 尺寸都变 → 指纹变化
    f.write_text("v2 新规则 " + "X" * 80, encoding="utf-8")
    r2 = await _read(f)
    text = str(r2["data"])
    assert "新规则" in text, "内容变化后必须回最新全文"
    assert "[文件已变更]" in text, "变更分支必须带 [文件已变更] 标记"
    assert "[已读]" not in text, "变更分支不应带 [已读] (回的是最新全文)"


# ── 4: 缓存命中 → [CACHED] 标记 + 真实内容 ───────────────────────────────────
async def test_cached_read_returns_marker_and_content(tmp_path):
    from core.multi_agent_v2.tools.cache import cache_files, clear_project_file_cache

    f = tmp_path / "proj_module_unique.py"
    f.write_text("CACHED_UNIQUE_TOKEN_abc = 1\n", encoding="utf-8")

    clear_project_file_cache()
    # 同一会话 id 注册缓存 (handler 用 args['_session_id'] 查缓存桶)
    cache_files({str(f)}, session_id="repeat-content-sid")
    try:
        r = await _read(f)
        assert r["ok"]
        assert "[CACHED]" in r["data"], "缓存命中必须保留 [CACHED] 标记 (Layer 6a 契约)"
        assert "CACHED_UNIQUE_TOKEN_abc" in r["data"], (
            "缓存命中必须附真实内容 (缓存层只存路径, 旧实现只回收据 → 收据陷阱)")
    finally:
        clear_project_file_cache()
