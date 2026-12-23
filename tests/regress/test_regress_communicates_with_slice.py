"""回归守卫: B4 逐步通信指令 communicates_with (2026-11-05, 板块 B4 / TECH_SPEC T4)

设计 (docs/TECH_SPEC_sharedbus_comm.md 板块 T4):
  workflow 每个节点可**可选**声明 `communicates_with: [labels]`:
    - 声明了 → 节点起跑时做 targeted query_ledger 切片 (只取这些 peer 的
      操作账本条目: 写了哪些文件 / 暴露哪些接口) 注入 prompt, token 有界;
    - 未声明 → 落回 B3 花名册注入 (默认行为零变化)。
  治「各写各的、接口零交集」。

  改动:
    - workflow_contract.py: GUIDE 文档可选字段 + `extract_communicates_with(script)`
      契约侧解析 (只允许不强制, 与产物文件名 label 门禁互不相干);
    - js_workflow._node_meta / _extract_dag_static: 静态 DAG 提取带上该字段;
    - orchestration/comm_directive.py (新): comm_targets / build_comm_slice
      (targeted 账本切片, token 有界, 未声明 → 空串);
    - orchestrator._execute_agent: 有声明 → 注入通信切片; 无 → 保持 B3 花名册;
    - completion_contract: 通信切片是脚手架, 整块剥离 (peer 的文件名不是本节点要求)。

  守卫断言:
    1. 契约可解析 communicates_with (可选字段; 未声明 → {} 且不产生违规)
    2. 契约产物文件名 label 门禁未被改坏 (声明了该字段的违规脚本照旧被拒)
    3. 静态 DAG 提取把 communicates_with 带进 node dict (对象/数组形态)
    4. 声明 communicates_with → 只注入目标 labels 的账本条目 (非目标 peer 不进)
    5. 未声明 → build_comm_slice 空串 → orchestrator 落回 B3 花名册 (负向)
    6. targeted 切片 token 有界 (max_chars 钳制 + 闭合标记保留)
    7. 端到端: _execute_agent 声明走通信切片、未声明走花名册
    8. 契约/自测门忽略通信切片块 (peer 产物不得变成本节点必需文件)
    9. 声明了但 peer 账本为空 → 仍注入"暂无记录"提示 (不静默空转)
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.orchestration.orchestrator as orch
from core.multi_agent_v2.orchestration import comm_directive as comm
from core.multi_agent_v2.orchestration import roster as roster_mod
from core.multi_agent_v2.workflow import js_workflow as wf
from core.multi_agent_v2.workflow import workflow_contract as contract
from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus
from core.multi_agent_v2.agents import completion_contract
from core.multi_agent_v2.agents import react_core


@pytest.fixture(autouse=True)
def _clean_state():
    """SharedBus 账本 / active dag 是全局状态 — 前后清, 防跨测试污染。"""
    bus = get_shared_bus()
    bus.clear_op_ledger()
    roster_mod.set_active_dag(None)
    yield
    bus.clear_op_ledger()
    roster_mod.set_active_dag(None)


def _dag_with_directive():
    return {
        "nodes": [
            {
                "label": "ui",
                "role": "coder",
                "depends": ["engine"],
                "communicates_with": ["engine"],
            },
            {"label": "engine", "role": "coder", "depends": []},
            {"label": "renderer", "role": "coder", "depends": []},
        ],
        "edges": [
            {"from": "engine", "to": "ui"},
            {"from": "renderer", "to": "ui"},
        ],
    }


def _seed(bus):
    bus.record_op(
        agent_id="ex_e1", node_label="engine", role="coder",
        op="write_file", target="~/Desktop/game/engine.js",
        exposed=["GameEngine", "step"], ok=True, ts=1000.0,
    )
    bus.record_op(
        agent_id="ex_r1", node_label="renderer", role="coder",
        op="write_file", target="~/Desktop/game/renderer.js",
        exposed=["drawFrame"], ok=True, ts=1100.0,
    )


# ─── 1. 契约解析 communicates_with (可选字段) ─────────────────────

def test_contract_extracts_communicates_with():
    script = """
    $dag({
      engine: { task: () => agent("引擎", { label: "engine" }), depends: [] },
      ui: {
        task: () => agent("界面", { label: "ui" }),
        depends: ["engine"],
        communicates_with: ["engine", "renderer"],
      },
    });
    """
    parsed = contract.extract_communicates_with(script)
    assert parsed == {"ui": ["engine", "renderer"]}, f"解析结果不对: {parsed}"


def test_contract_field_is_optional_and_tolerated():
    """负向: 不写 communicates_with → {} 且 lint 不因此产生违规 (允许不强制)"""
    script = """
    $dag({
      engine: { task: () => agent("引擎", { label: "engine" }), depends: [] },
      ui: { task: () => agent("界面", { label: "ui" }), depends: ["engine"] },
    });
    """
    assert contract.extract_communicates_with(script) == {}
    assert contract.lint_workflow_script(script) == [], "未声明该字段不得产生违规"
    # GUIDE 里必须写明它是可选项 (LLM 读 GUIDE 才知道能用)
    assert "communicates_with" in contract.WORKFLOW_CONTRACT_GUIDE
    assert "不写" in contract.WORKFLOW_CONTRACT_GUIDE


def test_contract_ignores_comm_text_inside_prompt_template():
    """模板串里的 communicates_with 说明文字不是代码声明 (与 depends 检查同口径)"""
    script = """
    $dag({
      ui: {
        task: () => agent(`请按 communicates_with: ["engine"] 的约定对齐接口`, { label: "ui" }),
        depends: [],
      },
    });
    """
    assert contract.extract_communicates_with(script) == {}


# ─── 2. 产物文件名 label 门禁未被改坏 ─────────────────────────────

def test_contract_label_gate_still_enforced_with_comm_field():
    """声明 communicates_with 不影响产物命名硬门禁: 违规脚本照旧被拒"""
    bad = """
    $dag({
      engine: {
        task: () => agent("写引擎, 产物 ~/Desktop/game/engine.js", { label: "engine" }),
        depends: [],
        communicates_with: ["ui"],
      },
      ui: {
        task: () => agent("写界面, 产物 ~/Desktop/game/interface.html", { label: "ui" }),
        depends: ["engine"],
      },
    });
    """
    violations = contract.lint_workflow_script(bad)
    assert any("interface.html" in v for v in violations), (
        f"产物文件名不含 label 必须照旧被拒: {violations}"
    )
    # 负向对照: 文件名带上 label → 通过 (uniq index.html 不算, 这里用显式名)
    good = bad.replace("interface.html", "ui_interface.html")
    assert contract.lint_workflow_script(good) == []


# ─── 3. 静态 DAG 提取带上 communicates_with ──────────────────────

def test_extract_dag_static_carries_communicates_with():
    script = """
    $dag({
      engine: { task: () => agent("引擎", { label: "engine" }), depends: [] },
      ui: {
        task: () => agent("界面", { label: "ui" }),
        depends: ["engine"],
        communicates_with: ["engine"],
      },
    });
    """
    dag = wf._extract_dag_static(script)
    assert dag is not None
    nodes = {n["label"]: n for n in dag["nodes"]}
    assert nodes["ui"].get("communicates_with") == ["engine"]
    assert "communicates_with" not in nodes["engine"], "未声明的节点不该凭空多出字段"


def test_extract_dag_static_array_form_carries_communicates_with():
    script = """
    $dag([
      { id: "engine", depends: [], task: () => agent("引擎", { label: "engine" }) },
      { id: "ui", depends: ["engine"], communicates_with: ["engine"],
        task: () => agent("界面", { label: "ui" }) },
    ]);
    """
    dag = wf._extract_dag_static(script)
    assert dag is not None
    nodes = {n["label"]: n for n in dag["nodes"]}
    assert nodes["ui"].get("communicates_with") == ["engine"]


# ─── 4. 声明 → 只注入目标 labels 的条目 ─────────────────────────

def test_declared_only_injects_target_peer_entries():
    _seed(get_shared_bus())
    text = comm.build_comm_slice(_dag_with_directive(), "ui", ledger=comm._default_ledger)
    assert text, "声明了 communicates_with 必须注入切片"
    assert "engine.js" in text, "目标 peer (engine) 的产物必须进切片"
    assert "GameEngine" in text, "目标 peer 暴露的接口必须进切片"
    assert "renderer.js" not in text, "未声明的 peer (renderer) 不得进切片"
    assert "drawFrame" not in text, "未声明 peer 的接口不得进切片"
    assert "query_peers" in text, "必须给兜底查询方式的提示"


def test_comm_targets_resolve_alias_to_agent_label():
    """declares 用节点 key, 账本记的是 agent label → 别名展开必须查得到"""
    dag = {
        "nodes": [
            {
                "label": "界面",
                "aliases": ["ui_agent"],
                "depends": [],
                "communicates_with": ["引擎"],
            },
            {"label": "引擎", "aliases": ["game_engine"], "depends": []},
        ],
        "edges": [],
    }
    get_shared_bus().record_op(
        agent_id="ex_g", node_label="game_engine", role="coder",
        op="write_file", target="game/engine.js", exposed=["Engine"], ok=True, ts=1.0,
    )
    assert comm.comm_targets(dag, "ui_agent") == ["引擎"]
    text = comm.build_comm_slice(dag, "ui_agent")
    assert "engine.js" in text and "Engine" in text, f"别名未展开 → 切片空转: {text}"


def test_comm_targets_excludes_self():
    dag = {
        "nodes": [
            {"label": "a", "depends": [], "communicates_with": ["a", "b"]},
            {"label": "b", "depends": []},
        ],
        "edges": [],
    }
    assert comm.comm_targets(dag, "a") == ["b"], "声明自己必须剔除 (本节点产物还没落账)"


# ─── 5. 未声明 → 空串 (落回 B3 花名册, 负向) ─────────────────────

def test_no_directive_returns_empty_slice():
    dag = {
        "nodes": [
            {"label": "engine", "depends": []},
            {"label": "ui", "depends": ["engine"]},
        ],
        "edges": [{"from": "engine", "to": "ui"}],
    }
    _seed(get_shared_bus())
    assert comm.build_comm_slice(dag, "ui") == "", "未声明 communicates_with 不得注入切片"
    assert comm.has_comm_directive(dag, "ui") is False
    # 无 dag / 未知节点同样空 (不炸)
    assert comm.build_comm_slice(None, "ui") == ""
    assert comm.build_comm_slice(dag, "不存在") == ""


# ─── 6. token 有界 ───────────────────────────────────────────────

def test_targeted_slice_token_bounded():
    bus = get_shared_bus()
    for i in range(40):
        bus.record_op(
            agent_id=f"ex_{i}", node_label="engine", role="coder",
            op="write_file",
            target=f"~/Desktop/game/very_long_directory/engine_module_{i}_" + "x" * 180 + ".js",
            exposed=[f"Fn{i}", "ExtraA", "ExtraB"], ok=True, ts=float(i),
        )
    text = comm.build_comm_slice(_dag_with_directive(), "ui", max_chars=300)
    assert len(text) <= 300 + 40, f"切片必须 token 有界, 实际 {len(text)}"
    assert text.startswith("<协作通信>") and text.endswith("</协作通信>"), (
        "截断后闭合标记必须保留"
    )
    assert "截断" in text, "截断必须可见"
    # 每 peer 只取最近几条 (不把 40 条全塞进去)
    assert "engine_module_39" in text, "应保留最近条目"


def test_comm_max_chars_env(monkeypatch):
    dag = _dag_with_directive()
    _seed(get_shared_bus())
    monkeypatch.setenv("XIAOLEI_COMM_MAX_CHARS", "120")
    text = comm.build_comm_slice(dag, "ui")
    assert len(text) <= 120 + 40, f"env 上限未生效: {len(text)}"
    monkeypatch.setenv("XIAOLEI_COMM_MAX_CHARS", "0")
    assert len(comm.build_comm_slice(dag, "ui")) > 120, "0 = 关截断"


# ─── 7. 端到端: _execute_agent 分流 ─────────────────────────────

class _FakeAgent:
    agent_id = "fake_agent"
    agent_name = "ui"
    role = "coder"

    def __init__(self):
        self._pool_original_id = "fake_agent"
        self._pool_original_name = "ui"
        self.last_activity_ref = [1e18]
        self.last_write_ref = [1e18]

    def reset(self):
        pass

    async def execute(self, task):
        self.captured = task
        from unittest.mock import MagicMock
        res = MagicMock()
        res.success = True
        res.output = "done"
        res.error = None
        res.diagnostic = None
        res.exit_reason = "plan_completed"
        res.execution_time = 0.1
        res.metadata = {}
        return res


def _drive_execute_agent(monkeypatch, label):
    import asyncio

    fake = _FakeAgent()

    async def _fake_acquire(_label=""):
        return fake

    monkeypatch.setattr(orch._agent_pool, "acquire", _fake_acquire)
    monkeypatch.setattr(
        orch._agent_pool, "release", lambda agent, standby=False, label="": None
    )
    asyncio.run(orch._execute_agent("原始任务正文", label, 120, {}))
    return fake.captured.description


def test_execute_agent_injects_comm_slice_when_declared(monkeypatch):
    _seed(get_shared_bus())
    roster_mod.set_active_dag(_dag_with_directive())
    desc = _drive_execute_agent(monkeypatch, "ui")
    assert "原始任务正文" in desc
    assert "<协作通信>" in desc, "声明了 communicates_with 必须注入通信切片"
    assert "engine.js" in desc and "GameEngine" in desc
    assert "renderer.js" not in desc, "只注入目标 labels 的条目"
    assert "协作花名册" not in desc, "声明后走 targeted 切片, 不叠加全量花名册"


def test_execute_agent_falls_back_to_roster_when_not_declared(monkeypatch):
    """负向: 未声明 → 默认行为 = B3 花名册 (语义零变化)"""
    dag = {
        "nodes": [
            {"label": "engine", "role": "coder", "depends": []},
            {"label": "ui", "role": "coder", "depends": ["engine"]},
        ],
        "edges": [{"from": "engine", "to": "ui"}],
    }
    roster_mod.set_active_dag(dag)
    desc = _drive_execute_agent(monkeypatch, "ui")
    assert "协作花名册" in desc, "未声明时必须落回 B3 花名册"
    assert "<协作通信>" not in desc, "未声明不得注入通信切片"


def test_js_script_directive_end_to_end(monkeypatch):
    """全链路: JS 脚本 (中文节点 key + 英文 agent label) → 静态提 DAG →
    声明的人生效 (别名解析后 curated 查得到 peer 账本)。"""
    script = """
    export default async function ({ $dag, agent }) {
      const r = await $dag({
        "引擎": {
          task: async () => await agent("写引擎 engine.js", { label: "game_engine" }),
          depends: [],
        },
        "界面": {
          task: async () => await agent("写界面", { label: "ui_bot" }),
          depends: ["引擎"],
          communicates_with: ["game_engine"],
        },
      });
      return r;
    }
    """
    dag = wf._extract_dag_static(script)
    assert dag is not None
    roster_mod.set_active_dag(dag)
    get_shared_bus().record_op(
        agent_id="ex_g", node_label="game_engine", role="coder",
        op="write_file", target="game/engine.js",
        exposed=["GameEngine"], ok=True, ts=5.0,
    )
    desc = _drive_execute_agent(monkeypatch, "ui_bot")
    assert "<协作通信>" in desc, "脚本声明的 communicates_with 必须生效"
    assert "engine.js" in desc and "GameEngine" in desc
    assert "原始任务正文" in desc


# ─── 8. 契约忽略通信切片 (peer 产物不是本节点要求) ───────────────
def test_completion_contract_ignores_comm_slice():
    _seed(get_shared_bus())
    slice_text = comm.build_comm_slice(_dag_with_directive(), "ui")
    task = (
        "请写 ~/Desktop/game/ui_main.html，并在写完后运行 python3 ui_selftest.py。\n\n"
        + slice_text
    )
    stripped = completion_contract.strip_agent_scaffold(task)
    assert "<协作通信>" not in stripped, "通信切片必须整块剥离"
    paths = completion_contract.extract_expected_write_paths(task)
    assert any("ui_main.html" in p for p in paths), "本节点自己的产物要求必须保留"
    assert not any("engine.js" in p for p in paths), (
        "peer 的产物不得被当成本节点必需文件"
    )


# ─── 9. 声明了但账本为空 → 仍注入提示 ───────────────────────────

def test_declared_peer_without_entries_still_explained():
    dag = {
        "nodes": [
            {"label": "ui", "depends": [], "communicates_with": ["engine"]},
            {"label": "engine", "depends": []},
        ],
        "edges": [],
    }
    text = comm.build_comm_slice(dag, "ui")
    assert "<协作通信>" in text, "声明了就必须注入 (哪怕账本为空)"
    assert "账本暂无操作记录" in text
    assert "query_peers" in text


# ─── 10. 规则 f 的 DAG 体扫描重构未被改坏 ───────────────────────

def test_dag_dep_label_confusion_still_detected():
    script = """
    $dag({
      架构设计: { task: () => agent("架构", { label: "arch_design" }), depends: [] },
      开发: {
        task: () => agent("写代码", { label: "dev" }),
        depends: ["arch_design"],
        communicates_with: ["架构设计"],
      },
    });
    """
    violations = contract.lint_workflow_script(script)
    assert any("depends 写成了" in v for v in violations), (
        f"depends 误写 label 必须照旧被拒: {violations}"
    )
    # 但 communicates_with 用 label/节点名都合法 —— 解析得出即可
    assert contract.extract_communicates_with(script) == {"开发": ["架构设计"]}


# ─── 11. T1 账本归因透传 (targeted 切片的数据来源) ───────────────

def test_orchestration_ledger_attribution_plumbing():
    """只有编排节点 (打了 _ledger_node_label 标记) 才把归因写进 RunContext。"""
    from core.multi_agent_v2.agents.middleware import RunContext

    class _OrchAgent:
        agent_id = "ex_abc"
        role = "coder"
        _ledger_node_label = "engine"
        _ledger_role = "coder"

    class _MainAgent:
        agent_id = "main"
        role = "assistant"

    ctx = RunContext("t")
    react_core._apply_orch_ledger_attribution(ctx, _OrchAgent())
    assert (ctx.agent_id, ctx.node_label, ctx.role) == ("ex_abc", "engine", "coder")

    ctx2 = RunContext("t")
    react_core._apply_orch_ledger_attribution(ctx2, _MainAgent())
    assert (ctx2.agent_id, ctx2.node_label, ctx2.role) == ("", "", ""), (
        "非编排会话不得入账 (负向)"
    )
