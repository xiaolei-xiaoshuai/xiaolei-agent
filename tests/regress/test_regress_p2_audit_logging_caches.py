# tests/regress/test_regress_p2_audit_logging_caches.py
"""P2 回归守卫: MCP 同名日志 / 全局缓存 LRU / stub 不进 LLM / stdout token 栈

根因(隐患诊断 V1 P2):
  P2-1: tool_registry.py:2633 两 server 同名工具静默加 {server}_ 前缀, 无日志, LLM 易选错。
  P2-2: tool_registry.py:87-88 模块级 _written_file_registry/_file_read_cache 长跑只增不清, 跨会话共享。
  P2-3: tool_registry.py:2602 每个 MCP server 暴露 xxx__stub (空 schema), LLM 误当真实工具调用 → 幻觉/误调入口。
  P2-4: spawn.py:118 模块级 _stdout_stack 跨并发子代理共享, 某子代理 cancel 时 LIFO pop 失配吞主代理输出。

修复落点:
  P2-1: _connect_mcp_servers_parallel 跨 server 同名改名处打 logger.warning (可审计)。
  P2-2: 加 _trim_to_cap (LRU size cap, 默认 512) + write 时 _trim_to_cap 调用。
  P2-3: get_tools_for_task 过滤 tags 含 "stub" 的工具, LLM 收不到裸 stub。
  P2-4: _push_stdout 返回 token, _pop_stdout(token) 精确配对, 异常 finally 恢复。

治本: 日志可审计 + 内存有界 + stub 不外泄 + 并发 stdout 不失配。

验收:
  - P2-1: 源码含 "已改名为" warning 日志
  - P2-2: _trim_to_cap 存在且被 write 调用; _CACHE_MAX_ENTRIES 有界
  - P2-3: get_tools_for_task 源码过滤 stub
  - P2-4: _push_stdout 返回 token, _pop_stdout 接受 token 参数
"""
import inspect

from core.multi_agent_v2.tools import tool_registry as tr
from core.multi_agent_v2.agents.subagent import spawn


def test_p2_1_mcp_rename_logged():
    """P2-1: 跨 server 同名改名处打 warning (可审计)"""
    src = inspect.getsource(tr.ToolRegistry._connect_mcp_servers_parallel)
    assert "已改名为" in src, "MCP 跨 server 同名改名应打 warning 日志"
    assert "logger.warning" in src


def test_p2_2_cache_lru_capped():
    """P2-2: 全局缓存 LRU 上限, 长跑内存不再单调增"""
    assert hasattr(tr, "_trim_to_cap"), "应有 _trim_to_cap LRU 截断函数"
    assert hasattr(tr, "_CACHE_MAX_ENTRIES"), "应有缓存 LRU 上限常量"
    assert tr._CACHE_MAX_ENTRIES > 0
    wh = inspect.getsource(tr._handle_write_file)
    assert "_trim_to_cap" in wh, "write 落注册表后应 _trim_to_cap 截断"
    d = {}
    for i in range(tr._CACHE_MAX_ENTRIES + 100):
        d[f"k{i}"] = i
    tr._trim_to_cap(d)
    assert len(d) <= tr._CACHE_MAX_ENTRIES, "截断后应不超过 cap"


def test_p2_3_stub_filtered_from_llm_tools():
    """P2-3: stub (tags 含 stub) 不进 LLM 工具列表"""
    src = inspect.getsource(tr.ToolRegistry.get_tools_for_task)
    assert '"stub" not in' in src or "'stub' not in" in src, \
        "get_tools_for_task 应过滤 tags 含 stub 的工具"


def test_p2_4_stdout_token_stack():
    """P2-4: _push_stdout 返回 token, _pop_stdout 用 token 精确配对"""
    import core.multi_agent_v2.agents.subagent.spawn as sp
    import sys
    # 2026-10-30 语义迁移: 原断言 `sys.stdout is sp._orig_stdout` 固化了 bug ——
    # `_orig_stdout` 是 import 期快照, 全屏 TUI 下那是"桥装上之前"的裸终端,
    # 栈空回到它就等于把 TUI 输出桥卸掉 (spinner 帧糊进输入行)。
    # 新语义: 栈空恢复到**压栈那一刻**的流, 见
    # tests/regress/test_regress_subagent_stdout_restore_keeps_tui_bridge.py
    before = sys.stdout
    tok = sp._push_stdout()
    assert isinstance(tok, int), "_push_stdout 应返回 token"
    print("子代理输出行")
    captured = sp._pop_stdout(tok)
    assert "子代理输出行" in captured, "token pop 应拿到该子代理捕获的输出"
    assert sys.stdout is before, "栈空时 sys.stdout 应恢复为压栈那一刻的流"


def test_p2_2_session_buckets_isolated(tmp_path):
    """P2-2②: 写去重按会话分桶 — 跨会话不互相拦截, 会话内自去重保留"""
    import asyncio
    from core.multi_agent_v2.tools import tool_registry as _tr
    _tr._written_file_registry.clear()

    class _FakeCtx:
        def __init__(self, sid):
            self.session_id = sid

    path = str(tmp_path / "shared.html")
    r_a1 = asyncio.run(_tr._handle_write_file(
        {"path": path, "content": "A-session write"}, ctx=_FakeCtx("sess_a")))
    assert r_a1.get("ok") is True

    # 跨会话: B 写同一路径不受 A 的去重记录影响
    r_b1 = asyncio.run(_tr._handle_write_file(
        {"path": path, "content": "B-session write"}, ctx=_FakeCtx("sess_b")))
    assert r_b1.get("ok") is True, "跨会话同路径不应被另一会话的去重记录卡住"

    # 会话内自去重保留 (2026-10-19 事实锚定迁移): 连写**全新内容** = 有进展, 不拦;
    # 改为反复写回**已写过的旧内容** (振荡/无进展) → streak 累计到阈值被拦截。
    for _i in range(9):
        _r = asyncio.run(_tr._handle_write_file(
            {"path": path, "content": f"B-iter-{_i}"}, ctx=_FakeCtx("sess_b")))
        assert _r.get("ok") is True, f"全新内容 (有进展) 不得被拦: {_r}"
    r_block = None
    for _j in range(12):
        _content = "B-session write" if _j % 2 == 0 else "B-iter-0"
        r_block = asyncio.run(_tr._handle_write_file(
            {"path": path, "content": _content}, ctx=_FakeCtx("sess_b")))
        if r_block.get("ok") is False:
            break
    assert r_block.get("ok") is False and "拦截" in str(r_block.get("error", "")), (
        "同会话同路径反复写回旧内容仍应被拦截 (自去重语义不丢)")

    # 旧全局桶: 无 ctx 调用走裸 path key, 不受会话桶影响
    _tr._written_file_registry.clear()
    r_legacy = asyncio.run(_tr._handle_write_file({"path": path, "content": "legacy"}))
    assert r_legacy.get("ok") is True
    assert path in _tr._written_file_registry, "无会话调用应落裸 path 全局桶"

    # 桶数量上限: 整桶淘汰最旧会话
    for _s in range(_tr._MAX_DEDUP_SESSIONS + 10):
        _tr._written_file_registry[f"s{_s}|/tmp/x"] = {
            "last_content": "x", "history": ["fp"], "no_progress": 0}
    _tr._trim_session_buckets(_tr._written_file_registry)
    _sessions = {k.split("|", 1)[0] for k in _tr._written_file_registry if "|" in k}
    assert len(_sessions) <= _tr._MAX_DEDUP_SESSIONS, "桶数超 cap 应整桶淘汰"
    assert f"s{_tr._MAX_DEDUP_SESSIONS + 9}|/tmp/x" in _tr._written_file_registry, "最新会话桶应保留"
