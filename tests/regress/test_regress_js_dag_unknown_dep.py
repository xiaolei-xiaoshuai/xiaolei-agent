"""回归测试: $dag 生成代码对不存在的 dep 名抛明确错误而非 TypeError

Bug (2026-10-17): /orchestrate LLM 生成的 DAG 里写了一个不存在的依赖名
(e.g. depends: ['gamdev'] 而实际节点名是 'game_dev')。
$dag 构建 inDegree 时直接读 graph[dep]，undefined.status 抛 TypeError，
Python 端拿到的是裸 TypeError 而非可读错误信息。

修复: 在 inDegree 构建阶段校验 dep 是否存在于 graph，不存在则抛
"$dag: unknown dependency ... " 明确错误。
"""
import re
import textwrap

from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow


def _extract_dag_source() -> str:
    """从 js_workflow.py 源码中提取生成的 $dag 函数 JS 代码（还原 f-string 双大括号）"""
    src = open("core/multi_agent_v2/workflow/js_workflow.py", encoding="utf-8").read()
    # $dag 生成块起始
    start = src.find("// ── $dag() — 声明式 DAG 图编排 ──")
    # 下一个顶层生成块起始（pipeline）
    end = src.find("// ── pipeline()", start)
    assert start > 0 and end > start, "未能定位 $dag 生成代码块"
    block = src[start:end]
    # 还原 f-string: 模板里 JS 的单大括号被写成 {{ }}
    block = block.replace("{{", "\x00L\x00").replace("}}", "\x00R\x00")
    # 去掉 Python f-string 占位符 {expr}（_generate_node_bridge 里没有，保险起见）
    # 还原单大括号
    block = block.replace("\x00L\x00", "{").replace("\x00R\x00", "}")
    # 只取 globalThis.$dag = ... 到其闭合
    m = re.search(r"globalThis\.\$dag = async function.*?\n\};", block, re.DOTALL)
    assert m, "未能提取 $dag 函数"
    return m.group(0)


def test_dag_source_has_unknown_dep_guard():
    """生成的 $dag 源码中必须包含 unknown dependency 校验"""
    dag_src = _extract_dag_source()
    assert "unknown dependency" in dag_src, (
        "$dag 生成代码缺少 unknown dependency 校验 — "
        "LLM 写错 dep 名时会直接抛 TypeError 而非可读错误"
    )
    # 校验必须在 inDegree 构建阶段（而非构边阶段，否则顺序依赖会误报）
    in_degree_pos = dag_src.find("const inDegree")
    guard_pos = dag_src.find("unknown dependency")
    assert in_degree_pos > 0 and guard_pos > in_degree_pos, (
        "unknown dependency 校验必须放在图完全建完之后的 inDegree 阶段，"
        "不能放在逐节点构边阶段（顺序依赖会误报）"
    )


def test_dag_source_uses_graph_dep_check_not_bare_access():
    """$dag 中读取 dep 节点 status 前必须确认 graph[dep] 存在"""
    dag_src = _extract_dag_source()
    # inDegree 循环里的防御性检查
    in_degree_block = dag_src[dag_src.find("const inDegree"):dag_src.find("const results")]
    assert "!graph[dep]" in in_degree_block, (
        "inDegree 构建阶段缺少 !graph[dep] 存在性检查"
    )
