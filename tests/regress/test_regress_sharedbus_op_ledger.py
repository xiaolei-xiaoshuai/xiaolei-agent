"""回归守卫: SharedBus 结构化操作账本 (T1 2026-11-05, B1 板块 T1)

设计 (docs/TECH_SPEC_sharedbus_comm.md B1):
  - SharedBus 新增有界 _op_ledger (deque maxlen=2000) + record_op + query_ledger,
    经 get_shared_bus() 单例暴露 — 未来 query_peers 查询工具 (T2) 的数据底座。
  - tool_registry 写侧接线: write_file / edit_file / shell 写的**成功路径**仅当
    ctx 带 agent_id/node_label (编排会话) 时调 record_op; 非编排场景 (主代理/
    子代理 spawn/无 ctx 直接调用) 不记, 防污染账本。
  - record_op 同步 + threading.Lock (工具成功路径可能无事件循环), 纯内存,
    绝无任何磁盘 I/O (不写 ~/.xiaolei/)。
  - 记账异常静默降级 — 不得阻断工具主流程。

守卫断言:
  1. record_op → query_ledger 往返: 字段完整, target 截断 200, exposed 限量 20
  2. 按 agent_id / node_label / op / since_ts / limit 过滤
  3. 有界: 记 2500 条只剩最近 2000 (最旧被挤掉), 再灌 10000 条仍不超 2000
  4. 编排上下文 write_file 成功 → 入账 (op=write_file, target=路径, exposed 提取)
  5. 负向: 非编排 ctx (归因字段全空) / ctx=None 成功写文件 → 账本 API 零调用、
     账本空、唯一 I/O 是用户指定目标 (tmp_path)。生产目录写保护由 conftest 的
     autouse _production_dir_write_guard 兜底 (任何 open(w) 落 _PRE_SANDBOX_XIAOLEI
     直接硬失败)。
  6. 门控语义 (_orchestration_op_ctx / _record_ledger_op): 无字段 getattr 防御、
     bus 异常静默降级不抛出。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus


@pytest.fixture
def clean_ledger():
    """SharedBus 是全局单例 — 前后清操作账本, 防跨测试污染 (hermetic)"""
    bus = get_shared_bus()
    bus.clear_op_ledger()
    yield bus
    bus.clear_op_ledger()


# ─── 1. record_op → query_ledger 往返 ─────────────────────────────


async def test_ledger_roundtrip_records_and_queries(clean_ledger):
    """记录一条 → 查回: 字段完整; target 截断 200 / exposed 限量 20 / ts 显式"""
    bus = clean_ledger
    long_target = "x" * 300
    big_exposed = [f"g{i}" for i in range(40)]
    bus.record_op(
        agent_id="ex_a1", node_label="chess_ui", role="coder",
        op="write_file", target=long_target, exposed=big_exposed,
        ok=True, ts=1000.0,
    )
    q = bus.query_ledger()
    assert len(q) == 1
    e = q[0]
    assert e["agent_id"] == "ex_a1"
    assert e["node_label"] == "chess_ui"
    assert e["role"] == "coder"
    assert e["op"] == "write_file"
    assert e["ok"] is True
    assert e["ts"] == 1000.0
    assert len(e["target"]) == 200 and e["target"] == "x" * 200, "target 必须截断到 200 字符"
    assert len(e["exposed"]) == 20 and e["exposed"] == [f"g{i}" for i in range(20)], \
        "exposed 必须限量 20 个"


async def test_ledger_query_filters(clean_ledger):
    """按 agent_id / node_label / op / since_ts / limit 精确过滤"""
    bus = clean_ledger
    bus.record_op("a1", "n1", "", "write_file", "f1", [], True, ts=100.0)
    bus.record_op("a1", "n2", "", "edit_file", "f2", ["G"], True, ts=200.0)
    bus.record_op("a2", "n1", "analyst", "shell", "cmd", None, True, ts=300.0)

    assert len(bus.query_ledger(agent_id="a1")) == 2
    assert len(bus.query_ledger(agent_id="a2")) == 1
    assert len(bus.query_ledger(node_label="n2")) == 1
    assert [e["op"] for e in bus.query_ledger(op="shell")] == ["shell"]
    assert [e["agent_id"] for e in bus.query_ledger(op="write_file")] == ["a1"]
    # since_ts: 只返回 ts >= since_ts
    assert len(bus.query_ledger(since_ts=100.0)) == 3
    assert [e["ts"] for e in bus.query_ledger(since_ts=150.0)] == [200.0, 300.0]
    # limit: 默认 50, 可传更大; 超过则截断
    assert len(bus.query_ledger(limit=2)) == 2
    assert len(bus.query_ledger(limit=100)) == 3
    # 组合过滤
    q = bus.query_ledger(agent_id="a1", op="edit_file")
    assert len(q) == 1 and q[0]["node_label"] == "n2"


# ─── 2. 有界: 不无限增长 ─────────────────────────────────────────


async def test_ledger_bounded_no_unbounded_growth(clean_ledger):
    """deque(maxlen=2000): 2500 条灌入只剩最近 2000; 再多灌 10000 条仍不超"""
    bus = clean_ledger
    for i in range(2500):
        bus.record_op("a", "n", "", "write_file", f"f{i}", [], True, ts=float(i))
    q = bus.query_ledger(limit=5000)
    assert len(q) == 2000, "必须被上界 2000 钳制"
    assert q[0]["ts"] == 500.0 and q[-1]["ts"] == 2499.0, "挤掉的是最旧的 500 条"
    # 再灌 10000 条 — 内存不得单调增长
    for i in range(2500, 12500):
        bus.record_op("a", "n", "", "write_file", f"f{i}", [], True, ts=float(i))
    q2 = bus.query_ledger(limit=5000)
    assert len(q2) == 2000, "持续灌入后仍只保留最近 2000 条"
    assert q2[0]["ts"] == 10500.0 and q2[-1]["ts"] == 12499.0


# ─── 3. 编排上下文 write_file 成功 → 入账 ────────────────────────


async def test_write_file_success_recorded_in_orchestration_ctx(clean_ledger, tmp_path):
    """ctx 带 agent_id/node_label (编排会话) 时, write_file 成功路径必须入账"""
    bus = clean_ledger
    p = tmp_path / "orch_write.md"
    ctx = RunContext("写一个页面")
    ctx.agent_id = "ex_node1"
    ctx.node_label = "chess_ui"
    ctx.role = "coder"
    ctx.session_id = "t_ledger_orch"
    content = "window.ChessGame = function(){}\nvar g = window.ChessGame;"

    res = await tr._handle_write_file({"path": str(p), "content": content}, ctx=ctx)
    assert res["ok"] is True, f"write_file 必须成功: {res}"
    assert p.exists(), "文件必须落到用户指定路径 (tmp_path)"

    entries = bus.query_ledger(agent_id="ex_node1", node_label="chess_ui")
    assert len(entries) == 1, "编排 write_file 成功必须恰好入账一条"
    e = entries[0]
    assert e["op"] == "write_file"
    assert e["target"] == str(p)
    assert e["role"] == "coder"
    assert e["ok"] is True
    assert "ChessGame" in e["exposed"], "window.X 暴露名必须被正则提取进 exposed"


# ─── 4. 负向: 非编排不入账, 不写生产目录 ────────────────────────


async def test_non_orchestration_ctx_not_recorded_no_production_write(
        clean_ledger, tmp_path, monkeypatch):
    """归因字段全空的 ctx / ctx=None: 写文件照样成功, 但账本 API 零调用。

    生产目录保护: 本测试在 conftest autouse _production_dir_write_guard 下运行 —
    任何写模式 open 落 _PRE_SANDBOX_XIAOLEI 会直接 AssertionError 硬失败;
    且 record_op 纯内存 (deque), 结构上就没有磁盘 I/O 可泄漏。
    """
    bus = clean_ledger
    calls = []
    # spy 掉账本 API — 非编排路径根本不该碰它
    monkeypatch.setattr(
        bus, "record_op",
        lambda *a, **k: calls.append((a, k)) or None,
        raising=False,
    )

    # 4a. 非编排 ctx (agent_id/node_label/role 全空)
    ctx = RunContext("写一个页面")
    assert ctx.agent_id == "" and ctx.node_label == "" and ctx.role == ""
    p1 = tmp_path / "plain_write.md"
    res1 = await tr._handle_write_file(
        {"path": str(p1), "content": "window.Z = 1\n"}, ctx=ctx)
    assert res1["ok"] is True
    assert p1.exists()
    assert calls == [], "非编排 ctx 成功路径不得调用 record_op"
    assert bus.query_ledger() == [], "非编排场景账本必须为空"

    # 4b. ctx=None (直接调用 / 老路径)
    p2 = tmp_path / "no_ctx_write.md"
    res2 = await tr._handle_write_file({"path": str(p2), "content": "hi"})
    assert res2["ok"] is True
    assert p2.exists()
    assert calls == [], "ctx=None 时不得入账"
    assert bus.query_ledger() == []


# ─── 5. 门控语义: _orchestration_op_ctx / _record_ledger_op ─────


def test_orchestration_gate_semantics():
    """ctx 带归因字段才记; 无字段对象 getattr 防御不炸"""
    # None / 裸 RunContext (全空) → 不记
    assert tr._orchestration_op_ctx(None) is None
    assert tr._orchestration_op_ctx(RunContext("t")) is None
    # 编排 ctx → 归因 dict
    ctx = RunContext("t")
    ctx.agent_id = "ex_a"
    ctx.node_label = "n1"
    got = tr._orchestration_op_ctx(ctx)
    assert got == {"agent_id": "ex_a", "node_label": "n1", "role": ""}
    # 老式 ctx 对象没有这些字段 → getattr 默认 '' → 不记 (不 AttributeError)
    legacy = SimpleNamespace(task_description="t")
    assert tr._orchestration_op_ctx(legacy) is None
    # 只设 node_label (agent_id 空) 也算编排 — 门控是「任一非空」
    half = RunContext("t")
    half.node_label = "solo"
    assert tr._orchestration_op_ctx(half)["node_label"] == "solo"


def test_record_ledger_op_silent_degradation_and_write(clean_ledger, monkeypatch):
    """记账走 bus.record_op; bus 异常时静默降级 (绝不影响工具主流程)"""
    bus = clean_ledger
    ctx = RunContext("t")
    ctx.agent_id = "ex_b"
    tr._record_ledger_op(ctx, "edit_file", "f.js", ["Game"])
    e = bus.query_ledger(agent_id="ex_b")
    assert len(e) == 1 and e[0]["op"] == "edit_file" and e[0]["exposed"] == ["Game"]

    # bus 坏了 → 不抛出
    def _boom(*a, **k):
        raise RuntimeError("bus down")
    monkeypatch.setattr(bus, "record_op", _boom, raising=False)
    tr._record_ledger_op(ctx, "shell", "echo hi", None, True)  # 不得 raise
    assert len(bus.query_ledger(agent_id="ex_b")) == 1, "降级路径不得产生脏条目"


# ─── 6. exposed 提取正则 (window/global/globalThis, 去重限量) ───


def test_extract_exposed_regex():
    content = (
        "window.A = 1; global.B = 2; globalThis.C = 3;\n"
        "window.A = 99; // 重复不重记\n"
        "const notExposed = 1;\n"
    )
    assert tr._extract_exposed(content) == ["A", "B", "C"]
    assert tr._extract_exposed("") == []
    assert tr._extract_exposed(None) == []
    many = "\n".join(f"window.v{i} = {i};" for i in range(50))
    got = tr._extract_exposed(many, cap=20)
    assert len(got) == 20 and got[0] == "v0" and got[-1] == "v19"
