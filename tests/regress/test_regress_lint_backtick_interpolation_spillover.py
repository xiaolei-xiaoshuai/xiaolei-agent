"""lint 反引号 ${} 插值串味 → 合规多 agent DAG 假违规（2026-11-03 国际象棋现场）。

事故: /orchestrate「在桌面写一个国际象棋游戏」，手写 5 节点 $dag 脚本（节点 prompt
里带 `${CONTRACT}` / `${c["架构设计"]}` 插值、唯一 index.html 产出者）被
`lint_workflow_script` 报 9 条假违规 → 打回 2 次 → 整条 DAG 打回 → 降级单 agent。
用户原话：「这么简单的任务都成功不了」。

根因（真·系统病根，与脚本写法无关）:
`_extract_call_args`（workflow_contract.py）的反引号 ${} 花括号帧用
`bt_stack.append(1)` 起帧、`< 0` 才落帧 —— 无嵌套花括号的 `${IDENT}` 的闭 `}`
只把帧 1→0，不落帧、不回反引号模式 → 参数文本越界串味进后续 agent() 调用 →
`_index_producers` 误计（5 而非 1）→ index.html 唯一产出者豁免失效 → 假违规。
同文件另两个扫描器（`_extract_object_body` / `_top_level_comma_spans`）起帧 1
但落帧条件是 `<= 0`，自洽、无此 bug —— 修的是 `_extract_call_args` 一处
（起帧 1→0，落帧条件不动）。

红线（不许回归）:
- 含 `${标识符}` / `${JSON.stringify({..})}` 插值的合规多 agent 脚本必须 0 违规
- 两个节点都写 index.html（2026-09-20 事故面）仍必须拒收
- 每个 agent() 的提取参数必须止于自己的调用边界（不串味）
"""
from core.multi_agent_v2.workflow.workflow_contract import (
    _find_agent_calls,
    lint_workflow_script,
)

# 内嵌合规多 agent DAG：3 个节点 prompt 都带 `${CONTRACT}` 插值，
# 唯一 index.html 产出者（集成节点）——修复前 lint 报 9 条假违规。
_CONTRACT = "`\n所有模块挂到全局命名空间 window.ChessGame（先声明 window.ChessGame = window.ChessGame || {}）。\n- 引擎: ChessGame.Engine（.makeMove/.isCheckmate/.undo）。\n- UI: ChessGame.UI（.mount/.showGameOver）。\n所有文件写入 ~/Desktop/chess_game/ 下。`"

_COMPLIANT_DAG = f"""
export const meta = {{
  name: "国际象棋游戏_多Agent协作",
  description: "架构设计 → 对象/引擎并行 → 渲染UI → 集成为 index.html",
  phases: [
    {{ title: "架构设计" }},
    {{ title: "并行开发" }},
    {{ title: "集成" }},
  ],
}}
const CONTRACT = {_CONTRACT}
export default async function () {{
  const ctx = await $dag({{
    架构设计: () => agent(
      `设计国际象棋游戏架构。
${{CONTRACT}}
用 write_file 把设计写入 ~/Desktop/chess_game/架构设计_DESIGN.md。`,
      {{ label: "架构设计", agentType: "Coder", timeout: 300 }}
    ),
    游戏引擎: {{
      depends: ["架构设计"],
      task: (c) => agent(
        `实现游戏引擎模块，写入 ~/Desktop/chess_game/src/游戏引擎.js。
${{CONTRACT}}
架构参考：${{c["架构设计"]}}
写完后用 execute_shell 跑 node --check。`,
        {{ label: "游戏引擎", agentType: "Coder", timeout: 300 }}
      ),
    }},
    集成: {{
      depends: ["游戏引擎"],
      task: (c) => agent(
        `集成节点：用 write_file 创建 ~/Desktop/chess_game/index.html，
按依赖顺序 <script src> 加载 src/ 下模块并自启动。`,
        {{ label: "集成", agentType: "Coder", isFinal: true, timeout: 300 }}
      ),
    }},
  }})
  return ctx["集成"]
}}
"""


class TestCallArgExtractionBoundary:
    """每个 agent() 的提取参数必须止于自己的调用边界（串味修复的核心）。"""

    def test_simple_identifier_interpolation(self):
        """`${IDENT}`（无嵌套花括号）不再把帧卡住 → 后续调用参数不串味。

        修复前: 第一次 `${X}` 后帧 1→0 不落帧、扫描器模式错乱，
        两个调用都提取不到正确参数（_find_agent_calls 丢调用 / 越界）。
        """
        script = """
export default async function () {
  const a = await agent(`A 步骤 ${X} 说明`, { label: "L1", timeout: 300 })
  const b = await agent(`B 步骤 ${Y} 说明`, { label: "L2", timeout: 300 })
  return [a, b]
}
"""
        calls = _find_agent_calls(script)
        assert len(calls) == 2, f"含 ${{标识符}} 插值的两个调用必须都提取成功: {len(calls)}"
        args1, args2 = calls[0][1], calls[1][1]
        assert "L1" in args1 and "L2" not in args1, f"调用 #1 参数串味进调用 #2: {args1[-120:]!r}"
        assert "L2" in args2 and "L1" not in args2, f"调用 #2 参数串味进调用 #1: {args2[-120:]!r}"

    def test_nested_object_in_interpolation(self):
        """`${JSON.stringify({a:1})}`（插值内有嵌套花括号）必须配平落帧。"""
        script = """
export default async function () {
  const a = await agent(`A ${JSON.stringify({a: 1})} 说明`, { label: "L1" })
  const b = await agent(`B ${JSON.stringify({b: 2})} 说明`, { label: "L2" })
  return [a, b]
}
"""
        calls = _find_agent_calls(script)
        assert len(calls) == 2, f"嵌套花括号插值后两个调用必须都提取成功: {len(calls)}"
        assert "L2" not in calls[0][1], "调用 #1 参数越界"
        assert "L1" not in calls[1][1], "调用 #2 参数越界"


class TestCompliantMultiAgentDagZeroViolations:
    """含 ${} 插值 + 唯一 index.html 产出者的合规 DAG 必须 0 违规（事故主体）。"""

    def test_compliant_dag_with_interpolation_passes(self):
        v = lint_workflow_script(_COMPLIANT_DAG)
        assert v == [], f"合规多 agent DAG（含 ${{}} 插值）被 lint 假违规打回（2026-11-03 病根回归）: {v}"

    def test_two_index_html_producers_still_rejected(self):
        """双产出者对照：串味修复不得把豁免门打没（2026-09-20 事故面保留）。

        两个节点都写 index.html + 带 ${{}} 插值 → 唯一产出者豁免不生效，必须拒收。
        """
        script = _COMPLIANT_DAG.replace(
            '集成: {\n      depends: ["游戏引擎"],',
            '集成: {\n      depends: ["游戏引擎"],\n    },\n    集成2: {\n      depends: ["游戏引擎"],',
        ).replace(
            '{ label: "集成", agentType: "Coder", isFinal: true, timeout: 300 }',
            '{ label: "集成", agentType: "Coder", isFinal: true, timeout: 300 },\n'
            '  集成2任务: {\n    depends: ["游戏引擎"],\n'
            '    task: (c) => agent(\n'
            '      `备用入口：用 write_file 在 ~/Desktop/chess_game/index.html 写一份说明页。`,\n'
            '      { label: "集成2", agentType: "Coder", timeout: 300 }\n'
            '    ),\n  },',
        )
        v = lint_workflow_script(script)
        assert v, "两个节点都写 index.html 仍必须拒收（豁免边界不许被串味修复打没）"
        assert any("index.html" in x for x in v)


class TestSiblingScannersUntouched:
    """同文件另两个扫描器起帧 1 + 落帧 <= 0，自洽无此 bug，行为不得变。"""

    def test_dag_depends_extraction_still_works(self):
        """$dag 的 depends 提取（_extract_object_body 路径）对 ${} 插值免疫。"""
        script = """
export default async function () {
  const ctx = await $dag({
    a: () => agent(`步骤 ${V} 描述`, { label: "alpha" }),
    b: { depends: "a", task: (c) => agent(`下一步 ${c["a"]}`, { label: "beta" }) },
  })
  return ctx["b"]
}
"""
        v = lint_workflow_script(script)
        assert v == [], f"depends 走节点 key 的合规 DAG 被误伤: {v}"
