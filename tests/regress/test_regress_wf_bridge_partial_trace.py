# tests/regress/test_regress_wf_bridge_partial_trace.py
"""回归守卫: JS 编排 bridge 失败 payload 携带 partial 执行轨迹（2026-10-25, cc-haha 只读画布）。

根因/理由: bridge.mjs 的成功路径回传 agentGraph(nodes/edges)+phases+logs,
但 catch 块只写 {success,error,stack} —— 失败快照永远 agent_graph={} ,
cc-haha 只读画布在 success=false 的终态上看不到"失败时哪些节点已完成"
（真实冒烟 2026-10-25: final 子代理 missing_deliverable 前 arch/fe 已跑完,
快照里 nodes=[] 与现场不符）。

修法: catch 块就地补全 —— 未闭合 phase 收口 + 回传 globalThis._agentCalls/
_dagEdges/_agentCount + phaseRecords/logs + meta 兜底（import 前失败时
module 未定义 → partialMeta 回退 unknown）。

风格: 不真起 Node/LLM —— 对 _generate_node_bridge 渲染出的 JS 本体做
结构守卫（catch 块必须含各字段 + f-string 双写花括号已正确还原成合法 JS）,
有 node 时追加 `node --check` 编译校验。
"""
import os
import re
import shutil
import subprocess
import tempfile


def _render_bridge() -> str:
    from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow

    return ClaudeCodeWorkflow()._generate_node_bridge(tempfile.mkdtemp(), budget_total=1000)


def _catch_block_of(main_body: str) -> str:
    # main() 内最后一段 catch（bridge 模板主入口的错误块; 前文多处小 catch 属原语实现）
    i = main_body.rindex("} catch (e) {")
    return main_body[i:]


def test_error_payload_carries_partial_trace(_hermetic_environment):
    src = _render_bridge()
    main_body = src[src.index("async function main()"):]
    catch = _catch_block_of(main_body)
    for field in ("partialMeta", "agentGraph", "globalThis._agentCalls",
                  "globalThis._dagEdges", "phaseRecords", "logs"):
        assert field in catch, f"失败 payload 缺 {field} —— 只读画布拿不到 partial 轨迹"
    # agentCount 必须是"调用总数"（_agentCalls.length）—— 旧实现数自增 label 计数器
    # （只在全脚本无人传 label 时才准）, 2026-10-25 冒烟: 3 个 agent 全带 label → 0
    success_section = main_body[: main_body.index("} catch (e) {", main_body.index("Running default export"))]
    assert "agentCount: globalThis._agentCalls.length" in success_section, "成功 payload agentCount 语义必须=调用总数"
    assert "agentCount: globalThis._agentCalls.length" in catch, "失败 payload agentCount 语义必须=调用总数"
    # 未闭合 phase 必须在失败路径也收口（否则 phase 记录缺 end 时间）
    assert re.search(r"phaseRecords\.forEach\(pr => \{ if \(!pr\.end\) pr\.end = Date\.now\(\); \}\)", catch), \
        "失败路径必须收口未闭合 phase"


def test_partial_meta_fallback_for_early_import_failure(_hermetic_environment):
    src = _render_bridge()
    catch = _catch_block_of(src[src.index("async function main()"):])
    # import 前失败时 module 未定义 → 兜底对象必须是**还原后的字面 JS**
    #（f-string 里双写 {{ }}, 渲染结果不能残留双花括号）
    assert '|| { name: "unknown", description: "" };' in catch, \
        "partialMeta 兜底对象花括号未还原 → 生成的 bridge.mjs 语法错"
    assert "|| {{ name:" not in catch, "f-string 双写花括号漏还原"


def test_rendered_bridge_compiles_with_node(_hermetic_environment):
    node = shutil.which("node")
    if not node:
        return  # node 缺失不阻塞（CI 无 node 时）
    src = _render_bridge()
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as f:
        f.write(src)
        p = f.name
    try:
        r = subprocess.run([node, "--check", p], capture_output=True, text=True)
        assert r.returncode == 0, f"渲染出的 bridge.mjs 过不了 node 编译: {r.stderr[:400]}"
    finally:
        os.unlink(p)


def test_fail_fast_entry_check_before_import(_hermetic_environment):
    """bridge 必须在 import 前按源码文本预检入口（无入口秒拒, 不烧顶层 agent 调用）。

    2026-10-25 R2 实证根因: ESM import 即执行顶层语句, 旧实现 import 之后才查
    default/run() → 无入口脚本先烧 60.5s 两次真实 LLM 调用才报错。
    """
    src = _render_bridge()
    main_body = src[src.index("async function main()"):]
    try_body = main_body[main_body.index("try {") : main_body.index("} catch (e) {")]
    import_i = try_body.index("await import(")
    precheck = try_body[:import_i]
    assert "hasEntry" in precheck, "入口预检必须在 import 之前（fail-fast）"
    assert "Workflow 脚本缺入口" in precheck, "缺入口错误文案必须指明两种合法入口写法"
    # 预检 regex 覆盖三种常见写法（default export / export function run / 具名导出 run）
    for pat in ("export\\s+default\\b", "function\\s+run\\b", "export\\s*\\{[^}]*\\brun\\b"):
        assert pat in precheck, f"入口预检漏了写法 {pat}"


def test_phase_elapsed_backfill_from_bridge_timestamps(_hermetic_environment):
    """Python 侧没记 phase 时, elapsed 必须用桥侧 ms 时间戳算（快照 phases[].elapsed 恒 0 根因）。"""
    from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow

    wf = ClaudeCodeWorkflow()
    res = wf._build_workflow_result(
        {"success": True, "phaseRecords": [{"title": "p", "start": 1000, "end": 5000}]},
        0.0, 1.0, None,
    )
    assert len(res.phases) == 1 and abs(res.phases[0].elapsed - 4.0) < 1e-6, \
        f"桥侧时间戳回填失效: elapsed={res.phases[0].elapsed}"


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
