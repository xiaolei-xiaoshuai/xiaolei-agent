"""回归守卫: query_peers 控制面查询工具 (T2 2026-11-05, B2 板块)

设计 (docs/TECH_SPEC_sharedbus_comm.md 板块 T2):
  给每个协作 agent 一个**主动查询**工具——查本 run 其它 agent 做了什么
  (写哪些文件/暴露哪些接口/结果)。消息为主、查为兜底: agent 先自己消息
  通信, 查不清楚才调 query_peers。数据底座是 T1 的 SharedBus 操作账本
  (record_op/query_ledger, 有界 deque, 经 get_shared_bus() 单例暴露)。

  改动:
    - tool_registry.py: 注册 ToolDefinition(name="query_peers",
      server=SERVER_BUILTIN, tags=["comm","query"], handler=_handle_query_peers),
      handler 调 get_shared_bus().query_ledger(...) 返回紧凑 JSON 列表
    - tool_executor.py: "query_peers" 加进 _NO_DEGRADE_TOOLS 集合
      (控制面工具, 系统拒绝不降级 execute_python)

  守卫断言:
    1. 工具注册成功 (ToolDefinition 在注册表中, 字段正确)
    2. 能查到 B1 账本条目 (record_op 后 handler 返回非空 JSON 列表)
    3. 按 agent_id / op 过滤
    4. 进 _NO_DEGRADE_TOOLS 不降级 (query_peers 在集合中)
    5. 负向: 无匹配条目时返回空 + 提示, 不报错 (ok=True, 非 err)
    6. since_ts 类型错误返回 err (retryable=False)
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr
from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus
from core.multi_agent_v2.agents.tool_executor import _NO_DEGRADE_TOOLS


@pytest.fixture
def clean_ledger():
    """SharedBus 是全局单例 — 前后清操作账本, 防跨测试污染 (hermetic)"""
    bus = get_shared_bus()
    bus.clear_op_ledger()
    yield bus
    bus.clear_op_ledger()


# ─── 1. 工具注册成功 ────────────────────────────────────────────────

def test_query_peers_registered_in_tool_defs():
    """query_peers 的 ToolDefinition 必须在 _SANDBOX_TOOL_DEFS 中, 字段正确"""
    defs = [t for t in tr._SANDBOX_TOOL_DEFS if t.name == "query_peers"]
    assert len(defs) == 1, "query_peers 必须恰好注册一次"
    td = defs[0]
    assert td.server == tr.SERVER_BUILTIN, "必须是内置工具 (SERVER_BUILTIN)"
    assert "comm" in td.tags and "query" in td.tags, "tags 必须含 comm 和 query"
    assert td.handler is tr._handle_query_peers, "handler 必须指向 _handle_query_peers"
    params = td.parameters
    assert params.get("type") == "object"
    props = params.get("properties", {})
    for field in ("agent_id", "node_label", "op", "since_ts", "limit"):
        assert field in props, f"参数 {field} 必须声明在 properties 中"
    assert params.get("required") == [], "全部参数可选, required 必须为空"


# ─── 2. 能查到 B1 账本条目 ─────────────────────────────────────────

async def test_query_peers_returns_ledger_entries(clean_ledger):
    """record_op 后, handler 必须返回含该条目的紧凑 JSON (ok=True, data 是 JSON)"""
    bus = clean_ledger
    bus.record_op(
        agent_id="ex_a1", node_label="chess_ui", role="coder",
        op="write_file", target="chess/board.py",
        exposed=["ChessGame", "moveBoard"], ok=True, ts=1000.0,
    )
    bus.record_op(
        agent_id="ex_a2", node_label="ai_engine", role="analyst",
        op="edit_file", target="chess/ai.py",
        exposed=["minimax"], ok=True, ts=1100.0,
    )

    result = tr._handle_query_peers({"limit": 100}, ctx=None)
    assert result["ok"] is True, f"查询必须成功: {result}"
    entries = json.loads(result["data"])
    assert len(entries) == 2, f"必须查到 2 条账本, 实际 {len(entries)}"
    assert entries[0]["agent_id"] == "ex_a1"
    assert entries[0]["op"] == "write_file"
    assert "ChessGame" in entries[0]["exposed"]
    assert entries[1]["agent_id"] == "ex_a2"


# ─── 3. 按 agent_id / op 过滤 ──────────────────────────────────────

async def test_query_peers_filters_by_agent_id_and_op(clean_ledger):
    """传 agent_id / op 必须精确过滤, 只返回匹配条目"""
    bus = clean_ledger
    bus.record_op("a1", "n1", "", "write_file", "f1.py", ["X"], True, ts=100.0)
    bus.record_op("a1", "n2", "", "edit_file", "f2.py", ["Y"], True, ts=200.0)
    bus.record_op("a2", "n1", "", "shell", "cmd", None, True, ts=300.0)

    # 按 agent_id 过滤
    res = tr._handle_query_peers({"agent_id": "a1"}, ctx=None)
    entries = json.loads(res["data"])
    assert all(e["agent_id"] == "a1" for e in entries)
    assert len(entries) == 2

    # 按 op 过滤
    res2 = tr._handle_query_peers({"op": "shell"}, ctx=None)
    entries2 = json.loads(res2["data"])
    assert len(entries2) == 1
    assert entries2[0]["op"] == "shell"
    assert entries2[0]["agent_id"] == "a2"

    # 组合过滤: agent_id + op
    res3 = tr._handle_query_peers({"agent_id": "a1", "op": "edit_file"}, ctx=None)
    entries3 = json.loads(res3["data"])
    assert len(entries3) == 1
    assert entries3[0]["node_label"] == "n2"


# ─── 4. 进 _NO_DEGRADE_TOOLS 不降级 ───────────────────────────────

def test_query_peers_in_no_degrade_tools():
    """query_peers 是控制面工具 — 连续失败不得降级 execute_python"""
    assert "query_peers" in _NO_DEGRADE_TOOLS, \
        "query_peers 必须在 _NO_DEGRADE_TOOLS 中 (控制面免降级)"


# ─── 5. 负向: 无匹配条目时不报错 ──────────────────────────────────

async def test_query_peers_no_match_returns_empty_ok_not_err(clean_ledger):
    """账本空 / 过滤无匹配 → ok=True + 提示文字, 不是 err"""
    bus = clean_ledger

    # 账本空 (无条目)
    res = tr._handle_query_peers({}, ctx=None)
    assert res["ok"] is True, f"空账本必须 ok=True, 实际: {res}"
    assert "无匹配" in res["data"], "空账本提示必须含『无匹配』"

    # 有账本但过滤条件无匹配 (未知 agent_id)
    bus.record_op("a1", "n1", "", "write_file", "f.py", [], True, ts=100.0)
    res2 = tr._handle_query_peers({"agent_id": "unknown_agent"}, ctx=None)
    assert res2["ok"] is True, f"未知 agent_id 必须 ok=True, 实际: {res2}"
    assert "无匹配" in res2["data"]
    assert "unknown_agent" in res2["data"], "过滤条件必须回显在提示里"


# ─── 6. since_ts 类型错误 → err (retryable=False) ────────────────

async def test_query_peers_bad_since_ts_type_returns_err(clean_ledger):
    """since_ts 传非数字 → err(retryable=False), 不静默忽略"""
    bus = clean_ledger
    bus.record_op("a1", "n1", "", "write_file", "f.py", [], True, ts=100.0)

    res = tr._handle_query_peers({"since_ts": "not_a_number"}, ctx=None)
    assert res["ok"] is False, f"非法 since_ts 必须 err, 实际: {res}"
    assert res.get("retryable") is False, "类型错误是确定性失败, retryable=False"


# ─── 7. limit 钳制: 传 0/负数 → 至少 1 条; 传 > 2000 → 截断到 2000 ─

async def test_query_peers_limit_clamped(clean_ledger):
    """limit 低于 1 钳制到 1; 高于 2000 钳制到 2000"""
    bus = clean_ledger
    for i in range(5):
        bus.record_op("a", "n", "", "write_file", f"f{i}", [], True, ts=float(i))

    # limit=0 → 钳制到 1, 返回 1 条
    res = tr._handle_query_peers({"limit": 0}, ctx=None)
    entries = json.loads(res["data"])
    assert len(entries) == 1, f"limit=0 应钳制到 1, 实际 {len(entries)} 条"

    # limit=5000 → 账本只有 5 条, 返回 5 条 (不超过账本实际数量)
    res2 = tr._handle_query_peers({"limit": 5000}, ctx=None)
    entries2 = json.loads(res2["data"])
    assert len(entries2) == 5

    # limit 是数字字符串 "3" → int() 转换成功
    res3 = tr._handle_query_peers({"limit": "3"}, ctx=None)
    entries3 = json.loads(res3["data"])
    assert len(entries3) == 3

    # limit 是非数字字符串 "abc" → err(retryable=False)
    res4 = tr._handle_query_peers({"limit": "abc"}, ctx=None)
    assert res4["ok"] is False, f"limit='abc' 必须 err, 实际: {res4}"
    assert res4.get("retryable") is False
