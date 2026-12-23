"""回归: 脚本忘写 return 时，桥要按节点自动汇总输出，而不是只报「编排完成但无结果」

## 现场（2026-11-03，`/orchestrate 2` 实跑 run 1793691332，`postfix_orch5`）

生成的脚本两个节点都写成了语句（没有赋值、也没有 `return`）：

```js
export default async function () {
  phase("笔记生成")
  await agent(`…在 ~/Desktop/postfix_orch5/postfix_orch5_notes.md 创建…`, {label: "notes_md", timeout: 60000})
  phase("代码生成")
  await agent(`…postfix_orch5_sort.py…`, {label: "sort_py", timeout: 300000, isFinal: true})
}
```

跑完：`~/Desktop/postfix_orch5/` 里**两个文件都在**、两个节点 `status=done`、
`success=true`，但 CLI 只打一句：

```
编排完成但无结果: 编排正常结束但没有任何返回结果（return 值为 undefined/null/空） ·
agent 2 个: 2 完成 / 0 失败 / 0 未收尾 · 常见原因: return 取了不存在的 ctx 键…
```

用户看到的是「白跑一场」，实际交付物齐全。

修法：`globalThis.agent()` 成功时把节点输出攒进 `_nodeOutputs`；
顶层 `output` 为空且有节点输出 → 自动汇总成 `### <label>\n\n<text>` 的正文，
error 换成中性提示「脚本没有 return 汇总结果，已按节点自动汇总 N 份输出」。
**一个节点输出都没有时保留原诊断**（`return ctx["集成"]` 取到 undefined 那种）。

守卫点：静态断言渲染后的桥里必须同时带 `_nodeOutputs` 初始化和自动汇总文案
（和 `test_regress_js_dag_silent_node_loss` 同一静态口径，零 LLM、零 node 运行）。
"""
import pytest

from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow

needs_node = pytest.mark.skipif(__import__("shutil").which("node") is None, reason="需要 node")


def _runtime_bridge() -> str:
    from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow

    return ClaudeCodeWorkflow()._generate_node_bridge("/tmp/probe", args_json="undefined")


def test_runtime_bridge_collects_node_outputs():
    """桥必须把每次 agent() 成功输出攒进 _nodeOutputs（初始化 + 采集 + 汇总三处都在）。"""
    src = _runtime_bridge()
    assert "globalThis._nodeOutputs = []" in src, "缺 _nodeOutputs 初始化"
    assert "_nodeOutputs.push(" in src, "agent() 成功时没攒输出"
    assert "自动汇总" in src, "空结果时没有自动汇总文案"


def test_runtime_bridge_keeps_diagnostic_when_no_node_output():
    """反面对照：一个节点输出都没有时必须保留原「没有任何返回结果」诊断。"""
    src = _runtime_bridge()
    assert "没有任何返回结果" in src, "缺空结果诊断文案"


@needs_node
def test_runtime_bridge_is_valid_js(tmp_path):
    """渲染出的桥必须过 node 编译（模板转义写错会在这里炸）。"""
    import subprocess

    p = tmp_path / "bridge.mjs"
    p.write_text(_runtime_bridge(), encoding="utf-8")
    r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]
