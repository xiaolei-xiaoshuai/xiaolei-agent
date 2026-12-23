"""回归守卫: tool_executor fetch_url 去重键优先 ctx._session_id (Fix B 稳定 id)

根因 (2026-10-17 缺陷2 收尾): 早期 fetch_url 的 handler 层 per-session LRU 去重键
只用公开 `ctx.session_id`。裸 run_react (不传 session_id) 恒为 "" → 所有 run 同落
全局去重桶 (sid='') → 新会话 / `-c` 续接再抓同 URL 被前一会话误去重, 拿到占位串
而非真实投影/截断输出 (e2e test_c 挂"语义判定")。

修复: fetch_url 注入 _session_id 改对齐 execute_shell/read_file 会话分桶 —
`str(getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or "")`,
优先 Fix B 的稳定 _session_id (每次裸 run_react 新建, 跨回合稳定), 退回公开
session_id, 再退回全局桶 ''。

守卫断言 (跑真 execute_tool_call, 捕获 handler 收到的 arguments):
  A. ctx._session_id 非空 + 公开 session_id 空 → 注入的 _session_id == _session_id
     (关键: 不是 "" 全局桶 — 若回归成只用 session_id, 这里会拿到 "")
  B. ctx._session_id 空 + 公开 session_id 非空 → 退回公开 session_id
  C. 两者都空 → 注入 '' (全局桶), 保持 0009 守卫的无会话分桶语义
"""

import pytest


class _FakeCtx:
    """最小 fake ctx — 只带 executor 注入块要读的字段, 不触发真实 ReAct。"""

    def __init__(self, internal_sid: str = "", public_sid: str = ""):
        self._session_id = internal_sid          # Fix B 稳定 id (裸 run_react 新建)
        self.session_id = public_sid            # 公开字段 (裸 run_react 恒 "")


class _CaptureChain:
    """捕获 handler 实际收到的 arguments (注入块在 _do_execute 前原地 setdefault)。"""

    def __init__(self):
        self.captured = None

    async def on_wrap_tool_call(self, ctx, tool_args):
        self.captured = tool_args["arguments"]
        # 与真 handler 同形: 成功返回, 不含 __tail_call__ → extract_tail_call 返回 None
        return {"success": True, "result": "stub"}


async def test_fetch_url_prefers_internal_session_id():
    """A: 裸 run_react 场景 — _session_id 非空 / 公开 session_id 空 → 用 _session_id"""
    import core.multi_agent_v2.agents.tool_executor as te
    tc = {"function": {"name": "fetch_url", "arguments": '{"url": "https://example.com/x", "timeout": 20}'}}
    ctx = _FakeCtx(internal_sid="SID_B", public_sid="")
    chain = _CaptureChain()
    await te.execute_tool_call(tc, chain=chain, ctx=ctx, tool_defs=[])
    assert chain.captured is not None, "handler 必须被调用"
    assert chain.captured.get("_session_id") == "SID_B", (
        f"fetch_url 去重键应优先 Fix B 稳定 _session_id, 实得 {chain.captured.get('_session_id')!r} "
        f"(若回归成只用公开 session_id 会误落全局桶 '' → 跨会话误去重)"
    )


async def test_fetch_url_falls_back_to_public_session_id():
    """B: _session_id 空 + 公开 session_id 非空 → 退回公开 session_id"""
    import core.multi_agent_v2.agents.tool_executor as te
    tc = {"function": {"name": "fetch_url", "arguments": '{"url": "https://example.com/y", "timeout": 20}'}}
    ctx = _FakeCtx(internal_sid="", public_sid="PUB")
    chain = _CaptureChain()
    await te.execute_tool_call(tc, chain=chain, ctx=ctx, tool_defs=[])
    assert chain.captured.get("_session_id") == "PUB", (
        f"无 Fix B id 时应退回公开 session_id, 实得 {chain.captured.get('_session_id')!r}"
    )


async def test_fetch_url_global_bucket_when_no_session():
    """C (回归): 两字段都空 → 注入 '' 全局桶, 与 0009 守卫的无会话分桶语义一致"""
    import core.multi_agent_v2.agents.tool_executor as te
    tc = {"function": {"name": "fetch_url", "arguments": '{"url": "https://example.com/z", "timeout": 20}'}}
    ctx = _FakeCtx(internal_sid="", public_sid="")
    chain = _CaptureChain()
    await te.execute_tool_call(tc, chain=chain, ctx=ctx, tool_defs=[])
    assert chain.captured.get("_session_id") == "", (
        f"无会话时应注入 '' 全局桶, 实得 {chain.captured.get('_session_id')!r}"
    )
