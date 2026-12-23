"""回归守卫: 大文件分段落读取 = 进展; 只有"同一段重复读/无新信息"才算循环。

## 现场 (2026-10-24, agent-benchmark-pipeline-repair 真机)

用户自己复盘的一句话最准:

  "我之前为了防止它过度执行一个大文件, 让它拆成小段; 然后又限制它不能重复读
   同一个文件 —— 相当于这个矛盾又升起了。"

矛盾的代码位置: `_handle_read_file` 的去重键是 **整文件**, 注释写得很直白:

    # 修复：不区分 offset/limit，只要读过同一文件就拦截（LLM 会用不同 offset 绕过去重）

于是"按 offset 分段读同一个大文件"= 每次都命中 `[已读]` 占位 →
`LoopDetectionMiddleware` Layer 6a 判成"无进展读" → 3 次警告 / 5 次硬杀。
另一条路 (shell `sed -n 'a,bp'`) 撞 Layer 1 "相同工具调用重复 5 次"。

结果: 同一份文件既被要求"拆小段读", 又被禁止"读同一个文件"。

## 新契约 (按用户拍板的 5 条)

1. 首读某文件某段 → 原文返回, 无 `[已读]`, 算进展。
2. **同一版本 + 同一段**重复读 → 不报错, 返回正文 + `[已读]` + **完整存档绝对路径**。
3. 文件被改动 → 版本失效, 所有段缓存清零, 回 `[文件已变更]` 最新内容。
4. 大输出 → `spill_full_text` 落 `truncated/` 内容寻址存档, 提示读路径而不是重跑命令。
5. 循环判定看"有没有新信息", 不按单纯次数硬杀:
   - 同一调用重复 N 次但**每次结果都不同**(有新信息) → 不杀, 改为注入强制收尾指令;
   - 同一调用重复 N 次且结果一模一样(世界没变) → 照旧硬杀。
"""
import json
import os
import re
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware
from core.multi_agent_v2.tools import tool_result as tr
from core.multi_agent_v2.tools.tool_result import from_handler
from core.multi_agent_v2.tools.tool_registry import _handle_read_file


# ── 夹具 ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_read_state(monkeypatch, tmp_path):
    """隔离 read_file 的模块级桶 + 让存档目录落在 tmp (不碰真实家目录)。"""
    state = tmp_path / "state"
    (state / "truncated").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(state))
    monkeypatch.setenv("XIAOLEI_LEGACY_DATA_DIR", str(tmp_path / "legacy"))
    for attr in ("_read_count", "_read_fingerprints"):
        setattr(_handle_read_file, attr, {})
    setattr(_handle_read_file, "_unique_files", set())
    yield


@pytest.fixture
def big_file(tmp_path):
    p = tmp_path / "pipeline.py"
    p.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 41)), encoding="utf-8")
    return p


def _archive_path(text: str):
    m = re.search(r"<(.*?truncated.*?\.txt)>", text)
    return m.group(1) if m else None


# ════════════════════════════════════════════════════════════════════════
# read_file: 按 (文件, 版本, 段) 幂等
# ════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_second_segment_is_progress_not_repeat(big_file):
    """分段读同一文件的**不同段** → 不得打 `[已读]` (这是进展, 不是循环)。"""
    r1 = await _handle_read_file(
        {"path": str(big_file), "offset": 1, "limit": 10, "_session_id": "s1"})
    d1 = from_handler(r1)
    assert "line_1 " in d1 and "line_10 " in d1
    assert "[已读]" not in d1, f"首读不得带 [已读]: {d1[:160]!r}"

    r2 = await _handle_read_file(
        {"path": str(big_file), "offset": 11, "limit": 10, "_session_id": "s1"})
    d2 = from_handler(r2)
    assert "line_11 " in d2 and "line_20 " in d2
    assert "[已读]" not in d2, (
        "第 2 段被当成'重复读同一个文件' → Layer 6a 会累加成无进展读并硬杀。"
        f"实际: {d2[:200]!r}"
    )

    r3 = await _handle_read_file(
        {"path": str(big_file), "offset": 21, "limit": 10, "_session_id": "s1"})
    d3 = from_handler(r3)
    assert "line_21 " in d3
    assert "[已读]" not in d3, f"第 3 段同样算进展: {d3[:200]!r}"


@pytest.mark.asyncio
async def test_same_segment_repeat_gives_content_and_archive_path(big_file):
    """同版本同段重复读 → `[已读]` + 正文仍在 + 完整存档绝对路径(可再读)。"""
    args = {"path": str(big_file), "offset": 11, "limit": 10, "_session_id": "s2"}
    await _handle_read_file(dict(args))
    d2 = from_handler(await _handle_read_file(dict(args)))

    assert "[已读]" in d2, "同一段第 2 次必须标出'这段没变'"
    assert "line_11 " in d2 and "line_20 " in d2, "重复读仍要附正文(收据陷阱)"
    arch = _archive_path(d2)
    assert arch and os.path.isabs(arch), f"必须给出存档绝对路径: {d2[:300]!r}"
    assert os.path.exists(arch), f"存档路径必须真实存在: {arch}"


@pytest.mark.asyncio
async def test_file_change_invalidates_all_segments(big_file):
    """文件被改 → 版本失效, 回 `[文件已变更]` 最新内容, 且不带 `[已读]`。"""
    await _handle_read_file(
        {"path": str(big_file), "offset": 1, "limit": 10, "_session_id": "s3"})
    big_file.write_text("\n".join(f"new_{i} = {i}" for i in range(1, 41)),
                        encoding="utf-8")
    d = from_handler(await _handle_read_file(
        {"path": str(big_file), "offset": 1, "limit": 10, "_session_id": "s3"}))

    assert "[文件已变更]" in d, f"改动后必须提示已变更: {d[:200]!r}"
    assert "[已读]" not in d
    assert "new_1 " in d and "new_10 " in d, "必须返回最新内容"


@pytest.mark.asyncio
async def test_other_session_same_segment_is_fresh(big_file):
    """另一会话读同一段 → 首读语义 (不串会话桶)。"""
    args = {"path": str(big_file), "offset": 1, "limit": 10}
    await _handle_read_file({**args, "_session_id": "sA"})
    d = from_handler(await _handle_read_file({**args, "_session_id": "sB"}))
    assert "[已读]" not in d


# ════════════════════════════════════════════════════════════════════════
# LoopDetectionMiddleware Layer 1: 看"有没有新信息", 不按次数硬杀
# ════════════════════════════════════════════════════════════════════════

def _ctx(task="大文件分段读取"):
    ctx = RunContext(task)
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    return ctx


def _pending_read(path):
    return [{"function": {"name": "read_file",
                          "arguments": json.dumps({"path": str(path)})}}]


def _read_result(path, text, sid="s"):
    return {"tool_call": {"name": "read_file",
                          "arguments": {"path": str(path), "_session_id": sid}},
            "success": True, "result": text, "quality": "ok"}


@pytest.mark.asyncio
async def test_repeat_calls_with_new_info_each_time_not_killed(tmp_path):
    """同一调用重复 6 次, 但每次结果都是新内容 → 不得硬杀, 只注入收尾指令。"""
    p = tmp_path / "big.py"
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = _ctx()
    hook = None
    for i in range(6):
        ctx._pending_tool_calls = _pending_read(p)
        hook = await mw.on_plan_check(ctx)
        assert ctx.interrupted is False, (
            f"第 {i + 1} 次'有新信息'的重复读被硬杀: {ctx.interrupted_reason!r}")
        ctx.tool_results.append(_read_result(p, f"📄 chunk {i}: " + "x" * 200 + f" {i}"))
        ctx._pending_tool_calls = []
    assert hook is None or hook.jump_to != "end"


@pytest.mark.asyncio
async def test_repeat_calls_with_only_counter_churn_still_killed(tmp_path):
    """守卫的守卫: 结果只是"第 N 次读取"在自增 (同一段反复读) ≠ 新信息 → 必须硬杀。

    工具层返回的 `[已读] …第 3 次读取` / `📊 …共 5 次调用` 自带自增计数器;
    若不剥掉这层噪声, "同一段读 20 次"会被误判成"每次都有新内容"→ 永不判死。
    """
    p = tmp_path / "stuck2.py"
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = _ctx()
    for i in range(1, 8):
        ctx._pending_tool_calls = _pending_read(p)
        await mw.on_plan_check(ctx)
        if ctx.interrupted:
            break
        ctx.tool_results.append(_read_result(
            p,
            f"[已读] '{p.name}' 第 1-10 行内容未变化（同一段第 {i} 次读取，已附全文）。\n"
            + "line_1 = 1\n" * 20
            + f"\n\n📊 已读取 1 个不同文件（共 {i} 次调用）"))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is True, "只有自增计数器在变 = 没有新信息, 必须硬杀"


@pytest.mark.asyncio
async def test_repeat_calls_without_new_info_still_killed(tmp_path):
    p = tmp_path / "stuck.py"
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = _ctx()
    hook = None
    failed_read = {"tool_call": {"name": "read_file",
                                 "arguments": {"path": str(p)}},
                   "success": False, "error": "路径不存在", "quality": "fail"}
    for _ in range(6):
        ctx._pending_tool_calls = _pending_read(p)
        hook = await mw.on_plan_check(ctx)
        if ctx.interrupted:
            break
        ctx.tool_results.append(failed_read)
        ctx._pending_tool_calls = []

    assert ctx.interrupted is True, "结果完全不变还反复调用, 必须硬杀"
    assert hook is not None and hook.jump_to == "end"
    assert "循环检测" in (ctx.last_error or "")
