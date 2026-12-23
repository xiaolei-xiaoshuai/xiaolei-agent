"""回归守卫: M6 压测修复 (2026-09-23) — 热搜素材完整回传 LLM

旧实现: N 条热搜只给 LLM 前 20 条, 注入文案却说 "如需全部请参考 prev 文本" —
那份 prev 文本从未注入过 (悬空指针) → 素材第 21 条起对 LLM 不可见, 模型只能
自造或反复重抓。修复后完整列表经 extra_contexts 直达 LLM 输入。
"""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr


def _hot_list_payload(n: int = 30) -> str:
    return json.dumps({
        "data": {"cards": [{"component": "hotList", "content": [
            {"word": f"热词{i}", "hotScore": str(1000 - i)} for i in range(n)
        ]}]}
    }, ensure_ascii=False)


async def _run_fetch(payload=None):
    async def fake_http(url, timeout=10):
        return payload or _hot_list_payload()

    # await 必须在 patch 上下文内 (否则 await 时 patch 已还原 → 真网络)
    with patch.object(tr, "_http_get", fake_http):
        return await tr._handle_fetch_url({"url": "https://example.com/hot"})


@pytest.mark.asyncio
async def test_hot_search_full_list_reaches_llm(tmp_path):
    result = await _run_fetch()
    assert result.get("ok") is True, f"抓取应成功: {result}"
    # 预览区只给前 20 条 (行为不变)
    assert "热词0" in result["data"] and "热词19" in result["data"]
    assert "热词20" not in result["data"]
    # 完整素材经 extra_contexts 直达 LLM — 第 21 条起不再丢失
    full = "\n".join(result.get("_extra_contexts", []))
    assert "热词29" in full, "第 30 条素材未回传 LLM (旧 bug: 悬空 'prev 文本' 指针)"
    assert "共 30 条" in full or "30" in full
    # 悬空指针话术必须消失
    assert "prev 文本" not in full, "仍引用从未注入的 prev 文本"


@pytest.mark.asyncio
async def test_hot_search_capped_at_300_with_honest_hint(tmp_path):
    result = await _run_fetch(payload=_hot_list_payload(500))
    full = "\n".join(result.get("_extra_contexts", []))
    assert "热词300" not in full, "超上限部分不得注入"
    assert "截断" in full, "截断必须明示 (诚实提示, 不装没截)"
