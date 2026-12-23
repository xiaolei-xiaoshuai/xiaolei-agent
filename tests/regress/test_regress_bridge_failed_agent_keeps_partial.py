# tests/regress/test_regress_bridge_failed_agent_keeps_partial.py
"""回归: JS 桥 `agent()` 失败但有机械交代时, 不得把整条编排吞成 "agent failed"。

## 现场 (2026-10-27 真机 `/orchestrate` 受控超时探针)

子代理读文件后被硬超时掐断，Python 侧已经给出机械交代
（`output` 非空 + `metadata.mechanical_fallback=True`），但 JS 桥旧实现对
`!result.success` **一律 throw**：

```
[JS!] [Bridge] Error: Error: agent failed
  编排完成但无结果: Error: agent failed
```

用户看到的就是"编排完成但无结果"，连"它读过什么"都没有 —— 与 69229af4
（7 个子代理 6 个失败 → 主代理自己从头读）同一条链路。

## 修法

JS 桥失败分支:
  - 有机械交代 → 返回该交代（`call.status` 仍记 failed + 记一条
    `mechanical_fallback` 压缩警告），让编排继续/收尾，用户能看到痕迹；
  - 没有交代 → 仍 throw（不假成功），但错误消息里带上 `output`（如果有）。

## 坑 (本文件同时钉住)

**真正运行的桥是 `js_workflow.py::_generate_node_bridge` 的 f-string**，
磁盘上的 `workflow/bridge.mjs` 只是参考副本。2026-10-27 第一版只改了
`bridge.mjs`，真机跑的还是旧桥（traceback 行号对不上才发现）。所以这里
断言的是**生成出来的那份**，并要求磁盘副本同步。
"""
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_MJS = REPO_ROOT / "core" / "multi_agent_v2" / "workflow" / "bridge.mjs"


@pytest.fixture(scope="module")
def runtime_bridge() -> str:
    from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow

    return ClaudeCodeWorkflow()._generate_node_bridge("/tmp/probe", args_json="undefined")


def _failure_branch(src: str) -> str:
    start = src.index("if (!result.success)")
    end = src.index("// non-fatal diagnostic on success", start)
    return src[start:end]


def test_runtime_bridge_is_valid_js(runtime_bridge, tmp_path):
    """生成的桥必须是合法 JS（模板转义写错会在这里炸）。"""
    import subprocess

    p = tmp_path / "bridge.mjs"
    p.write_text(runtime_bridge, encoding="utf-8")
    r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]


def test_failure_branch_reads_partial_output(runtime_bridge):
    branch = _failure_branch(runtime_bridge)
    assert "_partial" in branch
    assert "result.output" in branch


def test_mechanical_fallback_returns_instead_of_throwing(runtime_bridge):
    branch = _failure_branch(runtime_bridge)
    assert "mechanical_fallback" in branch, "机械交代标记丢了 → 又会吞成 agent failed"
    assert branch.index("return _partial") < branch.index("throw new Error")


def test_plain_failure_still_throws(runtime_bridge):
    branch = _failure_branch(runtime_bridge)
    assert "throw new Error(" in branch, "无交代时必须抛（不假成功）"


def test_disk_copy_stays_in_sync(runtime_bridge):
    """磁盘参考副本与运行时 f-string 必须语义一致（防只改一处）。"""
    disk = BRIDGE_MJS.read_text(encoding="utf-8")
    for marker in ("mechanical_fallback", "return _partial", "_partial ?"):
        assert marker in disk, f"bridge.mjs 缺 {marker!r}"
        assert marker in runtime_bridge, f"js_workflow.py 生成的桥缺 {marker!r}"


# ── 端到端 (真 JS 桥 ↔ 真 Python IPC, 假 py_agent, 无 LLM/网络) ─────────

_SCRIPT = '''
export const meta = { name: "probe", description: "x", phases: [{"title":"执行","detail":"x"}] }
export default async function() {
  phase("执行")
  return await agent("hi", { label: "探查", timeout: 200, isFinal: true })
}
'''


def _run_with_fake_agent(monkeypatch, ar):
    """让 JS 桥真的走一遍 agent() → Python IPC → 返回 ar。"""
    import asyncio

    from core.multi_agent_v2.workflow import js_workflow

    async def _fake(prompt, opts=None, *, subagent_type=None):
        return ar

    monkeypatch.setattr(js_workflow, "py_agent", _fake)
    return asyncio.run(js_workflow.run_claude_workflow(_SCRIPT))


def test_e2e_failed_agent_with_mechanical_output_survives(monkeypatch):
    """失败 + 机械交代 → 编排不中止, 交代原样出现在 workflow output。

    钉住两个坑:
      1. `AgentResult.__bool__` 返回 success → `result.output if result else None`
         会在失败时把 output 丢成 null（js_workflow 已改 `is not None`）；
      2. 桥收到 output 后必须 return 而不是 throw。
    """
    from core.multi_agent_v2.orchestration.orchestrator import AgentResult

    ar = AgentResult(
        success=False,
        output="## 机械汇总\n- 已读取 /tmp/a.py",
        error="超时",
        metadata={"mechanical_fallback": True},
        label="探查",
        agent_id="ex_test",
    )
    wr = _run_with_fake_agent(monkeypatch, ar)
    assert "已读取 /tmp/a.py" in str(wr.output or ""), (
        f"机械交代被吞了 (output={wr.output!r}, error={wr.error!r})"
    )


def test_e2e_failed_agent_without_output_still_fails(monkeypatch):
    """失败且无交代 → 编排如实失败, 且错误里带真实原因（不是 'agent failed'）。"""
    from core.multi_agent_v2.orchestration.orchestrator import AgentResult

    ar = AgentResult(success=False, output=None, error="超时", label="探查", agent_id="ex_x")
    wr = _run_with_fake_agent(monkeypatch, ar)
    assert wr.success is False, "没有交代时不许假成功"
    assert "超时" in str(wr.error or ""), f"真实原因丢了: {wr.error!r}"

