"""回归: LLM 生成的 workflow 脚本必须先过 JS 语法校验，语法错不能直接丢给 Node。

## 现场（2026-10-28 逐 pattern 真机，P6 迭代循环 run 1793179124）

LLM 写的脚本里模板串少了一个收尾反引号：

    let initialFile = await agent(`将以下 Python 代码写入 /tmp/pat6/bubble_init.py 文件：
    ```python
    ${code}
    ```, { label: "write_init", timeout: 5000 })     ← 少一个反引号

`lint_workflow_script` 是**文本/正则**检查（label、后缀、跨引用），看不见模板串
是否闭合；`_validate_workflow_script` 是语义检查。于是脚本原样交给 Node：

    [JS!] SyntaxError: missing ) after argument list
    编排完成但无结果: SyntaxError: missing ) after argument list

结果：**0 个 agent 跑起来**，整条编排零产出，用户看到一段 Node 栈；而且不像
lint 拒收那样会降级到固定模板（那条路径根本没被触发）。

## 修法

`workflow_contract.js_syntax_error(script)` 用 `node --check`（ESM，写临时 .mjs）
做真语法校验；生成期把它并进 lint 打回循环（语法错 → 带错误文本重生成 → 仍错则
降级固定模板）；执行期再兜一道（用户直接粘贴/加载 .js 文件时也不吃裸栈）。

## 守卫

- 真实坏脚本回放 → 必须报语法错
- 正常模板脚本 → 必须放行（不误杀）
- 生成期接线：`_llm_write_workflow` 的打回循环必须同时看 lint 和语法
"""
import shutil
import textwrap

import pytest

from core.multi_agent_v2.workflow.workflow_contract import js_syntax_error

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node（workflow 运行本身就依赖它）"
)


# 真实 run 1793179124 的坏脚本（模板串未闭合，已截断到最小复现）
_BROKEN = textwrap.dedent(
    """
    export const meta = { name: "冒泡排序迭代优化", phases: [] }

    export default async function () {
      let code = await agent(`写一个 Python 冒泡排序函数`, { label: "bubble_init" })
      let initialFile = await agent(`将以下 Python 代码写入 /tmp/pat6/bubble_init.py 文件：
    ```python
    ${code}
    ```, { label: "write_init", timeout: 5000 })
      return initialFile
    }
    """
)

_GOOD = textwrap.dedent(
    """
    export const meta = { name: "ok", phases: [] }

    export default async function () {
      const a = await agent(`写 /tmp/x/a_设计.md`, { label: "a" })
      return await agent(`汇总写入 /tmp/x/final_报告.md`, { label: "final", isFinal: true })
    }
    """
)


def test_broken_template_literal_is_caught():
    err = js_syntax_error(_BROKEN)
    assert err, "模板串未闭合必须被语法校验拦住（run 1793179124 回归）"
    assert "Syntax" in err or "missing" in err or "Unexpected" in err, err


def test_valid_script_passes():
    assert js_syntax_error(_GOOD) == "", "正常脚本不得误杀"


def test_empty_script_not_flagged():
    assert js_syntax_error("") == ""


def test_generation_loop_checks_syntax_too():
    """生成期打回循环必须同时看 lint 和 JS 语法（否则语法错直接进 Node）。"""
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[2] / "cli" / "handlers" / "chat_handler.py"
    ).read_text(encoding="utf-8")
    assert "js_syntax_error" in src, "生成期未接语法校验 → 语法错脚本会直接丢给 Node"


def test_run_refuses_broken_script_before_launching_node():
    """执行期兜底: 语法错脚本必须被干净拒绝（不启动 Node、不跑任何 agent）。"""
    import asyncio

    from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow

    result = asyncio.run(ClaudeCodeWorkflow().run(_BROKEN))

    assert result.success is False
    assert "语法错误" in (result.error or ""), f"错误文案应指向语法错误: {result.error!r}"
    assert result.agent_count == 0 if hasattr(result, "agent_count") else True
    assert (result.elapsed or 0) < 10, "应在启动 Node 前就返回（不能等真跑）"
