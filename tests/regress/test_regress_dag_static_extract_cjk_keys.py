"""回归守卫: _KEY_ENTRY_RE 裸 key 必须认 Unicode (CJK) 标识符

现场 (2026-11-20, 超级玛丽编排 run 1795144195_0111c922):
  LLM 写的 $dag 节点 key 是**裸中文标识符** (`架构设计: {...}`) — 合法 JS,
  但旧 _KEY_ENTRY_RE 裸 key 分支是 [A-Za-z_$][\w$]* (首字符 ASCII-only),
  匹配不上 → _split_top_level_entries 在第一个条目 break (宁缺勿错)
  → 0 节点 → _extract_dag_static 返回 None → 状态机空 DAG 转场,
  监控页整条 run 显示"暂无 DAG 数据"。

修法: 裸 key 分支改 \\w[\\w$]* (Python \\w 对 str 是 Unicode-aware)。

守卫断言:
  1. CJK 裸 key 对象形态 → 节点 + 依赖边都提到
  2. 全真实现形 (const ctx = await $dag({ 多行缩进, depends 跨节点中文引用))
  3. ASCII 裸 key 不回归
  4. 引号 key ("我的key" / '我的key') 不回归
  5. 数组形态不回归
  6. 负向: 无 $dag → None (宁缺勿错语义不变)
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))


def _pairs(dag):
    return {(e["from"], e["to"]) for e in dag["edges"]}


def test_cjk_bare_keys_object_form():
    """CJK 裸 key (旧正则的根因现场)"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  const results = await $dag({
    架构设计: { task: () => agent("设计", { label: "架构设计", role: "architect" }), depends: [] },
    游戏引擎: { task: () => agent("引擎", { label: "游戏引擎" }), depends: "架构设计" },
  });
  return results;
}
"""
    dag = jw._extract_dag_static(script)
    assert dag is not None, "CJK 裸 key 必须被静态提取 (旧正则整条 break 的根因)"
    labels = [n["label"] for n in dag["nodes"]]
    assert "架构设计" in labels and "游戏引擎" in labels
    assert ("架构设计", "游戏引擎") in _pairs(dag), "中文 depends 引用必须解析成边"


def test_cjk_keys_full_real_script_shape():
    """全真实现形: 多行缩进 + 字符串注释 + 中文 depends 串引 4 模块 + 集成收尾
    (超级玛丽 run 1795144195_0111c922 的脚本骨架)"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  // 超级玛丽风格游戏
  const ctx = await $dag({
    架构设计: {
      task: () => agent("设计游戏架构", { label: "架构设计", role: "architect" }),
      depends: [],
    },
    游戏引擎: {
      task: () => agent("实现引擎", { label: "游戏引擎" }),
      depends: "架构设计",
    },
    游戏对象: {
      task: () => agent("实现角色与碰撞", { label: "游戏对象" }),
      depends: "架构设计",
    },
    渲染与UI: {
      task: () => agent("渲染层与 HUD", { label: "渲染与UI" }),
      depends: "架构设计",
    },
    资源与音效: {
      task: () => agent("素材与音效", { label: "资源与音效" }),
      depends: "架构设计",
    },
    集成: {
      task: () => agent("集成并自测", { label: "集成", role: "integrator" }),
      depends: ["游戏引擎", "游戏对象", "渲染与UI", "资源与音效"],
    },
  });
  return ctx;
}
"""
    dag = jw._extract_dag_static(script)
    assert dag is not None
    labels = [n["label"] for n in dag["nodes"]]
    assert labels == ["架构设计", "游戏引擎", "游戏对象", "渲染与UI", "资源与音效", "集成"]
    p = _pairs(dag)
    for m in ("游戏引擎", "游戏对象", "渲染与UI", "资源与音效"):
        assert ("架构设计", m) in p, f"架构设计→{m} 边必须提取"
        assert (m, "集成") in p, f"{m}→集成 边必须提取"


def test_ascii_bare_keys_not_regressed():
    """ASCII 裸 key 行为不变 (既有守卫语义)"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  const results = await $dag({
    arch: { task: () => agent("x", { label: "arch" }), depends: [] },
    dev: { task: () => agent("y", { label: "dev" }), depends: ["arch"] },
  });
  return results;
}
"""
    dag = jw._extract_dag_static(script)
    assert dag is not None
    assert [n["label"] for n in dag["nodes"]] == ["arch", "dev"]
    assert ("arch", "dev") in _pairs(dag)


def test_quoted_keys_not_regressed():
    """引号 key (双/单引号) 行为不变"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  const results = await $dag({
    "我的key": { task: () => agent("x", { label: "我的key" }), depends: [] },
    '单引号': { task: () => agent("y", { label: "单引号" }), depends: "我的key" },
  });
  return results;
}
"""
    dag = jw._extract_dag_static(script)
    assert dag is not None
    assert [n["label"] for n in dag["nodes"]] == ["我的key", "单引号"]
    assert ("我的key", "单引号") in _pairs(dag)


def test_array_form_not_regressed():
    """数组形态 (ASCII id) 不受本次改动影响"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = """
export default async function run() {
  const results = await $dag([
    { id: "arch", depends: [], task: () => agent("x", { label: "arch", role: "architect" }) },
    { id: "dev", depends: ["arch"], task: () => agent("y", { label: "dev" }) },
  ]);
  return results;
}
"""
    dag = jw._extract_dag_static(script)
    assert dag is not None
    assert [n["label"] for n in dag["nodes"]] == ["arch", "dev"]
    assert ("arch", "dev") in _pairs(dag)


def test_no_dag_still_none():
    """无 $dag → None (宁缺勿错语义不因放宽而改变)"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    script = "export default async function run() { await agent('solo'); return 'ok'; }\n"
    assert jw._extract_dag_static(script) is None


def test_split_entries_direct_cjk():
    """_split_top_level_entries 单测: CJK 裸 key 切分不 break"""
    import core.multi_agent_v2.workflow.js_workflow as jw
    entries = jw._split_top_level_entries(" 甲: 1 , 乙: 2 , 丙: 3 ")
    keys = [k for k, _ in entries]
    assert keys == ["甲", "乙", "丙"], "多条目 CJK 裸 key 必须全部切出 (旧版第一个就 break)"
