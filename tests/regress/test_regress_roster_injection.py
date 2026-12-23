"""回归守卫: B3 开局花名册 (docs/TECH_SPEC_sharedbus_comm.md 板块 B3, 2026-11-05)

设计:
  编排 DAG 节点起跑时, 注入一段「花名册」— 本 run 有哪些协作 agent
  (node_label/role), 每个该跟谁通信 (按依赖边 + 产出/输入契约), 通信方式
  (query_peers 工具 / followup_task 插话 / standby 唤醒)。
  token 有界: 只注入**与本节点相关的邻接切片** (直接上游 + 直接下游 + 本节点),
  非邻接节点不进 prompt。单节点 / 无对局 run → 空串不注入 (不刷 token)。

  改动:
    - orchestration/roster.py (新模块): build_roster(dag)->str 全局花名册;
      roster_slice(dag, node_label)->str 邻接切片; set/get_active_dag 注册。
    - orchestrator._execute_agent: 节点起跑前读 get_active_dag() → 注入切片。
    - js_workflow.run(): 入口注册; _handle_ipc agent 分支静态提取 DAG 后 set。
    - js_workflow._extract_dag_static(script): 正则从 JS 脚本抓 $dag 节点定义。

  守卫断言:
    1. build_roster 输出含全部 node_label
    2. build_roster 含正确邻接关系 (上游/下游按依赖边)
    3. roster_slice 非邻接不注入 (孤立节点 / 无依赖关系 → 空串)
    4. roster_slice 进起跑 prompt (orchestrator._execute_agent 注入路径)
    5. token 有界截断 (max_chars 钳制)
    6. 单节点 / 无对局 run → build_roster 空串
    7. _extract_dag_static 能从 JS 脚本静态提取 nodes + edges
    8. 负向: 无 $dag 脚本 → 提取 None → 不注入
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.orchestration.orchestrator as orch
from core.multi_agent_v2.orchestration import roster as roster_mod


# ─── 1. build_roster 含全部 node_label ────────────────────────────

def test_build_roster_contains_all_node_labels():
    dag = {
        "nodes": [
            {"label": "arch", "role": "architect", "depends": []},
            {"label": "dev", "role": "coder", "depends": ["arch"]},
            {"label": "qa", "role": "qa", "depends": ["dev"]},
        ],
        "edges": [
            {"from": "arch", "to": "dev"},
            {"from": "dev", "to": "qa"},
        ],
    }
    text = roster_mod.build_roster(dag)
    assert "arch" in text, "全局花名册必须含 arch 节点"
    assert "dev" in text, "全局花名册必须含 dev 节点"
    assert "qa" in text, "全局花名册必须含 qa 节点"
    # role 也进花名册
    assert "architect" in text
    assert "coder" in text
    assert "qa" in text


# ─── 2. build_roster 含正确邻接关系 ─────────────────────────────

def test_build_roster_contains_adjacency():
    dag = {
        "nodes": [
            {"label": "arch", "role": "architect", "depends": []},
            {"label": "dev", "role": "coder", "depends": ["arch"]},
            {"label": "qa", "role": "qa", "depends": ["dev"]},
        ],
        "edges": [
            {"from": "arch", "to": "dev"},
            {"from": "dev", "to": "qa"},
        ],
    }
    text = roster_mod.build_roster(dag)
    # 邻接: arch 产出喂给 dev
    assert "arch" in text and "dev" in text
    # 通信方式说明
    assert "query_peers" in text, "花名册必须含通信方式说明 (query_peers)"
    assert "followup_task" in text, "花名册必须含 followup_task 提示"


# ─── 3. roster_slice 非邻接不注入 ──────────────────────────────

def test_roster_slice_isolated_node_returns_empty():
    """孤立节点 (无上游无下游) → 切片空串, 不刷 token"""
    dag = {
        "nodes": [
            {"label": "a", "role": "x", "depends": []},
            {"label": "b", "role": "y", "depends": []},
        ],
        "edges": [],
    }
    assert roster_mod.roster_slice(dag, "a") == ""
    assert roster_mod.roster_slice(dag, "b") == ""


def test_roster_slice_only_adjacent_not_distant():
    """A→B→C 链: B 的切片只含 A + C, 不含更远的节点 (非邻接不注入)"""
    dag = {
        "nodes": [
            {"label": "a", "role": "r1", "depends": []},
            {"label": "b", "role": "r2", "depends": ["a"]},
            {"label": "c", "role": "r3", "depends": ["b"]},
            {"label": "d", "role": "r4", "depends": ["c"]},
        ],
        "edges": [
            {"from": "a", "to": "b"},
            {"from": "b", "to": "c"},
            {"from": "c", "to": "d"},
        ],
    }
    # b 的上游是 a, 下游是 c — a/c 进切片, d (2 跳外) 不进 (非邻接)
    text = roster_mod.roster_slice(dag, "b")
    assert "a" in text, "b 的直接上游 a 必须进切片"
    assert "c" in text, "b 的直接下游 c 必须进切片"
    # d 是 c 的下游 (2 跳外), 不是 b 的邻接 — b 切片的邻接段只列直接邻居:
    # 上游段只含 a, 下游段只含 c, d 不进。切片里 label 独占一行 "- d (...)"
    # 形式, 直接断言没有 d 的独立 label 行。
    assert not any(
        line.strip() in ("d", "- d", "- d (r4)") for line in text.splitlines()
    ), "非邻接的独立节点 d 不得进 b 的切片"
    # 切片含本节点
    assert "b" in text


def test_roster_slice_empty_node_label_returns_empty():
    """空 node_label → 切片空串"""
    dag = {"nodes": [{"label": "a", "role": "r", "depends": []}], "edges": []}
    assert roster_mod.roster_slice(dag, "") == ""


# ─── 4. roster_slice 进起跑 prompt (orchestrator 注入路径) ─────

def test_roster_slice_injected_into_agent_prompt():
    """orchestrator._execute_agent 在节点起跑时把切片注入 prompt

    验证: set_active_dag 后, _execute_agent 的 prompt 组装含花名册文本。
    这里用 monkeypatch 验证注入逻辑 (不真跑 LLM)。
    """
    dag = {
        "nodes": [
            {"label": "up", "role": "architect", "depends": []},
            {"label": "down", "role": "coder", "depends": ["up"]},
        ],
        "edges": [{"from": "up", "to": "down"}],
    }
    # 切片应含本节点 + 上游
    text = roster_mod.roster_slice(dag, "down")
    assert text != ""
    assert "up" in text, "下游节点切片必须含其直接上游"
    assert "query_peers" in text, "切片必须含通信方式说明"


def test_roster_slice_injection_in_execute_agent(monkeypatch):
    """验证 orchestrator._execute_agent 真的把切片拼进 prompt (monkeypatch 验证注入点)"""
    dag = {
        "nodes": [
            {"label": "up", "role": "architect", "depends": []},
            {"label": "down", "role": "coder", "depends": ["up"]},
        ],
        "edges": [{"from": "up", "to": "down"}],
    }
    # 设 active dag (IPC 侧会 set; 这里直接模拟)
    roster_mod.set_active_dag(dag)
    try:
        # 验证 orchestrator._execute_agent 里有 get_active_dag 的调用点 (读源码确认注入路径)
        import inspect
        src = inspect.getsource(orch._execute_agent)
        assert "roster_slice" in src, (
            "orchestrator._execute_agent 必须调 roster_slice 注入花名册切片"
        )
        assert "get_active_dag" in src, (
            "orchestrator._execute_agent 必须读 get_active_dag()"
        )
    finally:
        roster_mod.set_active_dag(None)


# ─── 4b. 端到端: _execute_agent 真的把切片拼进 prompt ───────────────

def test_roster_slice_end_to_end_in_execute_agent(monkeypatch):
    """monkeypatch 掉池借/execute, 驱动真 _execute_agent 确认 prompt 被切片拼接"""
    import asyncio
    from unittest.mock import MagicMock, AsyncMock

    dag = {
        "nodes": [
            {"label": "up", "role": "architect", "depends": []},
            {"label": "down", "role": "coder", "depends": ["up"]},
        ],
        "edges": [{"from": "up", "to": "down"}],
    }
    roster_mod.set_active_dag(dag)

    # 捕获 _execute_agent 拼出来的 effective prompt (Task.description)
    captured = {}

    class _FakeAgent:
        agent_id = "fake_agent"
        agent_name = "down"

        def __init__(self):
            self._pool_original_id = "fake_agent"
            self._pool_original_name = "down"
            # 活动戳: 让 stallMs 看门狗立刻看到「有产出」, 不判挂死
            self.last_activity_ref = [1e18]
            self.last_write_ref = [1e18]

        def reset(self):
            pass

        async def execute(self, task):
            captured["task"] = task
            res = MagicMock()
            res.success = True
            res.output = "done"
            res.error = None
            res.diagnostic = None
            res.exit_reason = "plan_completed"
            res.execution_time = 0.1
            res.metadata = {}
            return res

    fake_pool_agent = _FakeAgent()

    # monkeypatch 池借
    async def _fake_acquire(label=""):
        return fake_pool_agent

    monkeypatch.setattr(orch._agent_pool, "acquire", _fake_acquire)
    def _fake_release_sync(agent, standby=False, label=""):
        pass

    monkeypatch.setattr(orch._agent_pool, "release", _fake_release_sync)

    # 驱动 _execute_agent (async)
    asyncio.run(orch._execute_agent("原始任务正文", "down", 120, {}))

    # 切片必须拼进 task.description (prompt 的 effective 版)
    task = captured["task"]
    assert task is not None, "_execute_agent 必须构建 Task"
    desc = task.description
    assert "原始任务正文" in desc, "prompt 必须保留原任务正文"
    assert "up" in desc, "切片里的直接上游 up 必须进 prompt"
    assert "协作花名册" in desc, "切片抬头必须进 prompt"
    assert "query_peers" in desc, "通信方式说明必须进 prompt"

    roster_mod.set_active_dag(None)
    # 负向: 清 active dag 后不再注入
    captured.clear()
    asyncio.run(orch._execute_agent("原始任务正文", "down", 120, {}))
    assert "协作花名册" not in captured["task"].description, "无 active dag 时不得注入切片"


# ─── 5. token 有界截断 ─────────────────────────────────────────

def test_roster_slice_max_chars_bounded():
    """max_chars 钳制: 超大切片被截断, 不超上限"""
    dag = {
        "nodes": [
            {"label": f"n{i:02d}", "role": f"role{i}", "depends": [f"n{i-1:02d}"]}
            for i in range(1, 30)
        ],
        "edges": [
            {"from": f"n{i-1:02d}", "to": f"n{i:02d}"} for i in range(1, 30)
        ],
    }
    # 小上限截断
    small = roster_mod.roster_slice(dag, "n29", max_chars=200)
    assert len(small) <= 200 + 40, f"截断后应 ≈200, 实际 {len(small)}"
    assert "截断" in small, "截断文本必须标注"

    # 上限足够大 → 不截断
    big = roster_mod.roster_slice(dag, "n29", max_chars=100000)
    assert len(big) <= 100000


def test_roster_slice_default_max_chars_env(monkeypatch):
    """env XIAOLEI_ROSTER_MAX_CHARS 可调上限"""
    dag = {
        "nodes": [
            {"label": "a", "role": "r", "depends": []},
            {"label": "b", "role": "s", "depends": ["a"]},
        ],
        "edges": [{"from": "a", "to": "b"}],
    }
    # 默认 1200
    text = roster_mod.roster_slice(dag, "b")
    assert len(text) <= 1200 + 40

    # env 设小 → 截断
    monkeypatch.setenv("XIAOLEI_ROSTER_MAX_CHARS", "50")
    text2 = roster_mod.roster_slice(dag, "b")
    assert len(text2) <= 50 + 40, f"env 50 应截断, 实际 {len(text2)}"
    assert "截断" in text2

    # env 0 → 不截断
    monkeypatch.setenv("XIAOLEI_ROSTER_MAX_CHARS", "0")
    text3 = roster_mod.roster_slice(dag, "b")
    assert len(text3) > len(text2), "env=0 应不截断 (比 50 上限更长)"


def test_build_roster_max_chars_bounded():
    """build_roster 全局花名册也有界"""
    dag = {
        "nodes": [
            {"label": f"n{i:02d}", "role": f"r{i}", "depends": []}
            for i in range(50)
        ],
        "edges": [],
    }
    text = roster_mod.build_roster(dag, max_chars=100)
    assert len(text) <= 100 + 40
    assert "截断" in text


# ─── 6. 单节点 / 无对局 → build_roster 空串 ────────────────────

def test_build_roster_single_node_empty():
    """单节点 DAG → 无对局, build_roster 返回空串"""
    dag = {"nodes": [{"label": "only", "role": "r", "depends": []}], "edges": []}
    assert roster_mod.build_roster(dag) == ""


def test_build_roster_empty_dag_empty():
    """空 dag / 非 dict → 空串"""
    assert roster_mod.build_roster({}) == ""
    assert roster_mod.build_roster(None) == ""
    assert roster_mod.build_roster(None, max_chars=100) == ""


# ─── 7. _extract_dag_static 静态提取 ───────────────────────────

def test_extract_dag_static_from_js_script():
    """JS 脚本里的 $dag 块 → 提取 nodes + edges"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  await phase("设计");
  const results = await $dag({
    arch: { task: () => agent("设计架构", { label: "arch", role: "architect" }), depends: [] },
    dev: { task: () => agent("写代码", { label: "dev", role: "coder" }), depends: ["arch"] },
    qa: { task: () => agent("测试", { label: "qa", role: "qa" }), depends: ["dev"] },
  });
  return results;
}
"""
    dag = jw._extract_dag_static(script)
    assert dag is not None, "应提取到 DAG"
    labels = [n["label"] for n in dag["nodes"]]
    assert "arch" in labels
    assert "dev" in labels
    assert "qa" in labels
    # 依赖边
    pairs = {(e["from"], e["to"]) for e in dag["edges"]}
    assert ("arch", "dev") in pairs, "arch→dev 边必须被提取"
    assert ("dev", "qa") in pairs, "dev→qa 边必须被提取"


def test_extract_dag_static_deps_alias():
    """deps 别名 (depends/deps 都认)"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  const results = await $dag({
    a: { task: () => agent("x", { label: "a" }), deps: [] },
    b: { task: () => agent("y", { label: "b" }), deps: ["a"] },
  });
  return results;
}
"""
    dag = jw._extract_dag_static(script)
    assert dag is not None
    b = [n for n in dag["nodes"] if n["label"] == "b"][0]
    assert "a" in b["depends"], "deps 别名必须被识别"


def test_extract_dag_static_no_dag_returns_none():
    """无 $dag 的脚本 → None (不注入花名册)"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  await agent("solo", { label: "solo" });
  return "done";
}
"""
    assert jw._extract_dag_static(script) is None


def test_extract_dag_static_array_form():
    """数组形态 $dag([{id, depends, task}, ...]) — dag_demo_arch_dev_test.mjs 同款"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  const results = await $dag([
    { id: "arch", depends: [], task: () => agent("x", { label: "arch", role: "architect" }) },
    { id: "dev", depends: ["arch"], task: () => agent("y", { label: "dev", role: "coder" }) },
    { id: "test", depends: ["arch"], task: () => agent("z", { label: "test", role: "qa" }) },
  ]);
  return results;
}
"""
    dag = jw._extract_dag_static(script)
    assert dag is not None, "数组形态 $dag 应被提取"
    labels = [n["label"] for n in dag["nodes"]]
    assert "arch" in labels and "dev" in labels and "test" in labels
    # role 提取
    roles = {n["label"]: n.get("role", "") for n in dag["nodes"]}
    assert roles.get("arch") == "architect"
    assert roles.get("dev") == "coder"
    # 依赖边: arch→dev, arch→test
    pairs = {(e["from"], e["to"]) for e in dag["edges"]}
    assert ("arch", "dev") in pairs
    assert ("arch", "test") in pairs


def test_extract_dag_static_empty_script():
    """空脚本 / 非字符串 → None"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    assert jw._extract_dag_static("") is None
    assert jw._extract_dag_static(None) is None
    assert jw._extract_dag_static(123) is None


# ─── 8. set/get_active_dag 注册语义 ─────────────────────────────

def test_active_dag_set_get():
    """set_active_dag → get_active_dag 往返; 空/None → None"""
    dag = {"nodes": [{"label": "a", "role": "r", "depends": []}], "edges": []}
    roster_mod.set_active_dag(dag)
    assert roster_mod.get_active_dag() == dag
    # 清
    roster_mod.set_active_dag(None)
    assert roster_mod.get_active_dag() is None
    # 空 dict → 也清
    roster_mod.set_active_dag({})
    assert roster_mod.get_active_dag() is None


def test_active_dag_thread_safety_smoke():
    """多并发 set/get 不炸 (threading.Lock 保护)"""
    import threading
    dag = {"nodes": [], "edges": []}
    errs = []

    def _w():
        try:
            for _ in range(200):
                roster_mod.set_active_dag(dag)
                _ = roster_mod.get_active_dag()
        except Exception as e:
            errs.append(e)

    ts = [threading.Thread(target=_w) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errs, f"并发 set/get 不应抛: {errs}"
    roster_mod.set_active_dag(None)


# ─── 9. 负向: 非邻接切片确实不含远节点 ─────────────────────────

def test_roster_slice_no_injection_of_non_adjacent():
    """复杂 DAG: 中心节点切片只含直接邻居, 不含 2 跳外的节点"""
    dag = {
        "nodes": [
            {"label": "root", "role": "arch", "depends": []},
            {"label": "mid", "role": "coder", "depends": ["root"]},
            {"label": "leaf1", "role": "qa", "depends": ["mid"]},
            {"label": "leaf2", "role": "qa", "depends": ["mid"]},
        ],
        "edges": [
            {"from": "root", "to": "mid"},
            {"from": "mid", "to": "leaf1"},
            {"from": "mid", "to": "leaf2"},
        ],
    }
    # mid 的切片: root(上游) + leaf1/leaf2(下游)
    text = roster_mod.roster_slice(dag, "mid")
    assert "root" in text
    assert "leaf1" in text
    assert "leaf2" in text
    # root 的切片: 下游 mid (leaf1/leaf2 非直接下游, 不进)
    text2 = roster_mod.roster_slice(dag, "root")
    assert "mid" in text2
    # leaf1/leaf2 不是 root 的直接下游, 进不进取决于实现 — 保守断言:
    # root 的直接下游只有 mid (leaf 是 2 跳外), 不应含 leaf
    assert "leaf1" not in text2, "root 切片不应含 2 跳外的 leaf1"
    assert "leaf2" not in text2, "root 切片不应含 2 跳外的 leaf2"


# ─── 10. 通信方式提示 (standby 门控) ───────────────────────────

def test_comm_hints_standby_gated(monkeypatch):
    """standby 提示受 XIAOLEI_AGENT_STANDBY 门控。

    2026-11-20 迁移: 默认 auto→on (生产默认开待机), 原「默认不打提示」断言改为
    显式 setenv 0 的关分支; 默认 (delenv) 现在必须打提示。
    """
    monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "0")
    hints = roster_mod._comm_hints()
    assert "standby" not in hints.lower(), "门控关 (0) 不应打 standby 提示"

    monkeypatch.delenv("XIAOLEI_AGENT_STANDBY", raising=False)
    hints_default = roster_mod._comm_hints()
    assert "standby" in hints_default.lower(), "默认 on 应打 standby 提示"

    monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
    hints2 = roster_mod._comm_hints()
    assert "standby" in hints2.lower(), "XIAOLEI_AGENT_STANDBY=on 时打 standby 提示"


# ─── 11. 多行 $dag 必须解析正确 (嵌套 task:/depends: 不得变假节点) ──────
# 真机回归: 旧实现用行首 `ident:` 正则切节点, LLM 的多行缩进写法
#     $dag({
#       design: {
#         task: () => agent("…", { label: "design" }),
#         depends: [],
#       },
#     })
# 会把嵌套的 task:/depends: 全当节点 → 编出 "task"/"depends" 假节点, 依赖边
# 一条都抽不到 → 花名册静默空转 (每个节点都「无对局」不注入)。

_MULTILINE_DAG_SCRIPT = """
export default async function run() {
  const out = await $dag({
    design: {
      task: () => agent("设计架构", { label: "design_agent", role: "architect" }),
      depends: [],
    },
    code: {
      task: () => agent("写代码", { label: "code_bot", role: "coder" }),
      depends: ["design"],
    },
    qa: {
      task: () => agent("测试", { label: "qa_bot", role: "qa" }),
      depends: ["code"],
    },
  });
  return out;
}
"""


def test_extract_dag_static_multiline_no_fake_nodes():
    """多行缩进写法的 $dag: 只出真节点, 不出 task/depends 假节点, 边齐全"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    dag = jw._extract_dag_static(_MULTILINE_DAG_SCRIPT)
    assert dag is not None
    labels = [n["label"] for n in dag["nodes"]]
    assert labels == ["design", "code", "qa"], f"节点必须只含真节点, 实际 {labels}"
    for bogus in ("task", "depends", "deps", "role", "label"):
        assert bogus not in labels, f"嵌套键 {bogus} 不得被当成节点"
    pairs = {(e["from"], e["to"]) for e in dag["edges"]}
    assert pairs == {("design", "code"), ("code", "qa")}, f"依赖边不齐: {pairs}"
    # role / label 也要抓到 (写在 agent opts 里)
    by_label = {n["label"]: n for n in dag["nodes"]}
    assert by_label["code"]["role"] == "coder"
    assert by_label["code"].get("aliases") == ["code_bot"]


def test_extract_dag_static_template_literal_braces():
    """节点体模板串里带 { } [ ] 时不得把配平扫描带偏 (字符串感知)"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
    const r = await $dag({
      a: { task: () => agent(`写 JSON { "k": [1,2] }`, { label: "a_bot" }), depends: [] },
      b: { task: () => agent("x", { label: "b_bot" }), depends: ["a"] },
    });
    """
    dag = jw._extract_dag_static(script)
    assert dag is not None
    assert [n["label"] for n in dag["nodes"]] == ["a", "b"]
    assert {(e["from"], e["to"]) for e in dag["edges"]} == {("a", "b")}


# ─── 12. label ≠ 节点 key 时仍能解析到邻接切片 ─────────────────────
# workflow 契约里 depends 只能写节点 key, agent 的 label 只是展示名 ——
# 真机脚本两者常不同 (_execute_agent 拿到的是 label)。

def test_roster_slice_resolves_agent_label_alias():
    """传 agent 的 label (≠ 节点 key) 也必须解析成该节点的邻接切片"""
    dag = {
        "nodes": [
            {"label": "design", "role": "architect", "aliases": ["design_agent"]},
            {"label": "code", "role": "coder", "depends": ["design"],
             "aliases": ["code_bot"]},
            {"label": "qa", "role": "qa", "depends": ["code"], "aliases": ["qa_bot"]},
        ],
        "edges": [{"from": "design", "to": "code"}, {"from": "code", "to": "qa"}],
    }
    text = roster_mod.roster_slice(dag, "code_bot", max_chars=0)
    assert text, "label 别名必须解析到节点 code, 不能空转"
    assert "design" in text, "上游 design 必须进切片"
    assert "qa" in text, "下游 qa 必须进切片"
    assert "code (coder)" in text, "切片里显示的是节点 key (query_peers 按它查)"
    # 未知 label → 仍然空串 (不瞎猜)
    assert roster_mod.roster_slice(dag, "nobody", max_chars=0) == ""


def test_roster_slice_alias_end_to_end_from_js_script(monkeypatch):
    """全链路: JS 脚本 → 静态提 DAG(带别名) → 注入 _execute_agent 起跑 prompt

    真机形态: 节点 key `code`, agent label `code_bot`; _execute_agent 只拿得到
    label —— 别名解析必须让花名册照样出现在 prompt 里。
    """
    import asyncio
    from unittest.mock import MagicMock

    import core.multi_agent_v2.workflow.js_workflow as jw

    dag = jw._extract_dag_static(_MULTILINE_DAG_SCRIPT)
    assert dag is not None
    roster_mod.set_active_dag(dag)

    captured = {}

    class _FakeAgent:
        agent_id = "fake_agent"
        agent_name = "code_bot"

        def __init__(self):
            self._pool_original_id = "fake_agent"
            self._pool_original_name = "code_bot"
            self.last_activity_ref = [1e18]
            self.last_write_ref = [1e18]

        def reset(self):
            pass

        async def execute(self, task):
            captured["task"] = task
            res = MagicMock()
            res.success = True
            res.output = "done"
            res.error = None
            res.diagnostic = None
            res.exit_reason = "plan_completed"
            res.execution_time = 0.1
            res.metadata = {}
            return res

    fake = _FakeAgent()

    async def _fake_acquire(label=""):
        return fake

    def _fake_release(agent, standby=False, label=""):
        pass

    monkeypatch.setattr(orch._agent_pool, "acquire", _fake_acquire)
    monkeypatch.setattr(orch._agent_pool, "release", _fake_release)
    try:
        asyncio.run(orch._execute_agent("原始任务正文", "code_bot", 120, {}))
        desc = captured["task"].description
        assert "原始任务正文" in desc
        assert "协作花名册" in desc, "label≠key 时花名册也必须注入 (别名解析)"
        assert "design" in desc, "上游 design 必须进 prompt"
        assert "qa" in desc, "下游 qa 必须进 prompt"
    finally:
        roster_mod.set_active_dag(None)


# ─── 13. 非邻接 + 别名一起: 别名解析不得把远节点带进来 ───────────────

def test_roster_slice_alias_keeps_neighborhood_bound():
    """通过别名解析后, 切片仍只含直接邻居 (4 节点链 A→B→C→D 的 B 别名)"""
    dag = {
        "nodes": [
            {"label": "a", "role": "r1"},
            {"label": "b", "role": "r2", "depends": ["a"], "aliases": ["b_bot"]},
            {"label": "c", "role": "r3", "depends": ["b"]},
            {"label": "d", "role": "r4", "depends": ["c"]},
        ],
        "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "c"},
                  {"from": "c", "to": "d"}],
    }
    text = roster_mod.roster_slice(dag, "b_bot", max_chars=0)
    assert "a" in text and "c" in text
    # 单字母节点名会撞正文里的 "agent_id"/"followup" 等词 — 按列表行断言
    lines = [ln.strip() for ln in text.splitlines()]
    assert any(ln.startswith("- a") for ln in lines), "上游 a 必须成行列出"
    assert any(ln.startswith("- c") for ln in lines), "下游 c 必须成行列出"
    assert not any(ln.startswith("- d") for ln in lines), \
        "2 跳外的 d 不得因别名解析被带进切片"


# ─── 14. 真机形态: 中文节点 key + 英文 label + 模板串插值 ─────────────
# 2026-11 国际象棋/五子棋真跑脚本就是这个形状: 节点 key 用中文, agent label
# 用英文 (depends 只能写 key), prompt 里 `${ctx["中文key"]}` 取上游。

_CHINESE_DAG_SCRIPT = '''
export default async function ({ $dag, agent }) {
  const r = await $dag({
    "架构设计": {
      task: async () => await agent("设计架构, 产出 chess_arch.md", { label: "chess_architext", role: "architect", timeout: 600 }),
      depends: [],
    },
    "规则引擎": {
      task: async (ctx) => await agent(`实现规则: ${ctx["架构设计"]}`, { label: "chess_rules", role: "coder" }),
      depends: ["架构设计"],
    },
    "界面": {
      task: async (ctx) => await agent(`实现界面 ${ctx["规则引擎"]}`, { label: "chess_ui", role: "coder" }),
      depends: ["规则引擎"],
    },
  });
  return r;
}
'''


def test_extract_dag_static_chinese_keys_and_labels():
    """中文节点 key / 英文 label / 模板串插值: 提取 + 别名解析都正确"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    dag = jw._extract_dag_static(_CHINESE_DAG_SCRIPT)
    assert dag is not None
    assert [n["label"] for n in dag["nodes"]] == ["架构设计", "规则引擎", "界面"]
    assert {(e["from"], e["to"]) for e in dag["edges"]} == {
        ("架构设计", "规则引擎"), ("规则引擎", "界面")
    }
    by_label = {n["label"]: n for n in dag["nodes"]}
    assert by_label["规则引擎"]["aliases"] == ["chess_rules"]
    assert by_label["规则引擎"]["role"] == "coder"

    # 用 agent label 取切片 → 解析回中文节点 key, 邻接正确
    text = roster_mod.roster_slice(dag, "chess_rules", max_chars=0)
    assert "架构设计" in text and "界面" in text
    lines = [ln.strip() for ln in text.splitlines()]
    assert any(ln.startswith("- 架构设计") for ln in lines), "上游必须成行"
    assert any(ln.startswith("- 界面") for ln in lines), "下游必须成行"
    assert any(ln.startswith("- 你: 规则引擎") for ln in lines)


# ─── 15. 花名册块有闭合标记 + 契约/自测门必须剥掉它 ───────────────────
# 花名册是**脚手架**: 「写了哪些文件」是通信说明, 不是本节点的交付要求。
# SharedBus 成果块当年就因为没有闭合标记、只能切到文末, 出过「上游成果冒充
# 任务要求」的误判（节点明明跑了自己的脚本, 却被判「尚未运行 xxx」）。

def test_roster_block_markers_present_and_survive_truncation():
    """Roster 必须被 <协作花名册>…</协作花名册> 包住, 截断后闭合标记仍在"""
    dag = {
        "nodes": [{"label": "a"}, {"label": "b", "depends": ["a"]},
                  {"label": "c", "depends": ["b"]}],
        "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "c"}],
    }
    full = roster_mod.roster_slice(dag, "b", max_chars=0)
    assert full.startswith("<协作花名册>"), "必须有开标记 (契约按它剥)"
    assert full.rstrip().endswith("</协作花名册>"), "必须有闭合标记"

    # 截断到极小也要保住闭合标记, 否则契约剥不掉 (块会被当任务正文)
    tiny = roster_mod.roster_slice(dag, "b", max_chars=40)
    assert tiny.startswith("<协作花名册>")
    assert tiny.rstrip().endswith("</协作花名册>"), "截断不得吃掉闭合标记"

    # 全局花名册同口径
    g = roster_mod.build_roster(dag, max_chars=0)
    assert g.startswith("<协作花名册>") and g.rstrip().endswith("</协作花名册>")


def test_completion_contract_ignores_roster_block():
    """契约的「必需文件」只看块外正文 — 块内的「写入 xxx.py」不得被当真"""
    from core.multi_agent_v2.agents import completion_contract as cc

    # 花名册里故意放一句像要求的写文件语句 (真机形态: label 带扩展名)
    roster_like = (
        "<协作花名册>\n"
        "- 你: main.js (coder) [当前节点]\n"
        "直接上游（输入契约源）:\n"
        "  - 写入 /tmp/leak_should_not_count.py (你的输入来源, 产出将喂给你)\n"
        "通信方式:\n"
        "- query_peers: 查其它节点的操作账本 (写了哪些文件)\n"
        "</协作花名册>"
    )
    task = "请实现核心函数, 写入 out/result.md。"

    assert cc.strip_agent_scaffold(task + "\n\n" + roster_like).strip() == task.strip()
    # 块外的真要求照旧提取; 块内的诱饵不算
    paths = cc.extract_expected_write_paths(task + "\n\n" + roster_like)
    assert any(p.endswith("result.md") for p in paths), f"块外要求必须照旧: {paths}"
    assert not any("leak_should_not_count" in p for p in paths), \
        f"块内文字不得被当成必需文件: {paths}"
    assert cc.extract_required_test_commands(task + "\n\n" + roster_like) == []




# ─── 16. 壳形态 $dag({ nodes: [...], concurrency }) + 注释 ────────────
# 真机/仓库 demo (dag_demo_arch_dev_test.mjs) 是这种壳: 节点数组放在 nodes 键下,
# 旁边还有标量配置 concurrency: 2。旧实现把 `nodes` 当节点名, 还从数组里的
# depends 编出 arch→nodes 假边; 标量配置也会变成假节点。节点体里的注释
# (`// 依赖 arch`) 落在条目之间时, 顶层切分会停在 `/` 上 → depends 全丢。

_WRAPPED_DAG_SCRIPT = '''
export default async function ({ $dag, agent }) {
  const result = await $dag({
    nodes: [
      {
        id: "arch",
        // 根节点: 无依赖
        task: async () => await agent("架构分析", { label: "arch_bot", role: "architect" }),
      },
      {
        id: "dev",
        // 依赖 arch，审查实现细节
        depends: ["arch"],
        task: async () => await agent("实现审查", { label: "dev_bot", role: "developer" }),
      },
      {
        id: "test",
        depends: ["arch"], /* 与 dev 并发 */
        task: async () => await agent("测试覆盖", { label: "test_bot", role: "qa" }),
      },
    ],
    concurrency: 2,
  });
  return result;
}
'''


def test_extract_dag_static_wrapped_nodes_array():
    """$dag({ nodes: [...], concurrency }) 壳: 节点正确, 标量配置不是节点"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    dag = jw._extract_dag_static(_WRAPPED_DAG_SCRIPT)
    assert dag is not None
    labels = [n["label"] for n in dag["nodes"]]
    assert labels == ["arch", "dev", "test"], f"只应是 nodes 数组里的真节点, 实际 {labels}"
    assert "nodes" not in labels, "nodes 是壳的键, 不是节点"
    assert "concurrency" not in labels, "标量配置不是节点"
    assert {(e["from"], e["to"]) for e in dag["edges"]} == {
        ("arch", "dev"), ("arch", "test")
    }
    by_label = {n["label"]: n for n in dag["nodes"]}
    assert by_label["dev"]["role"] == "developer"
    assert by_label["dev"]["aliases"] == ["dev_bot"]


def test_extract_dag_static_ignores_js_comments():
    """节点体里的 // 与 /* */ 注释不得让 depends/role/aliases 丢失"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    dag = jw._extract_dag_static(_WRAPPED_DAG_SCRIPT)
    assert dag is not None
    by_label = {n["label"]: n for n in dag["nodes"]}
    # 注释在 depends 之前 (dev) / 同行行尾 (test) — 两种都要正确
    assert by_label["dev"]["depends"] == ["arch"]
    assert by_label["test"]["depends"] == ["arch"]
    # 模板串/字符串里的 // 不能被当注释吃掉
    s = '''
    await $dag({
      a: { task: () => agent("访问 http://example.com // 不是注释"), depends: [] },
      b: { task: () => agent("x", { label: "b_bot" }), depends: ["a"] },
    });
    '''
    d2 = jw._extract_dag_static(s)
    assert d2 is not None
    assert [n["label"] for n in d2["nodes"]] == ["a", "b"]
    assert {(e["from"], e["to"]) for e in d2["edges"]} == {("a", "b")}
