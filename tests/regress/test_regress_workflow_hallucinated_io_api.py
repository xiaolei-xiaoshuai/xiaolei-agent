"""回归: workflow 脚本调用桥接层不存在的 I/O 全局（write/read/fs.*）必须在生成期打回。

## 现场（2026-10-28 逐 pattern 真机，⑦ 产出→验证 run 1793180894）

LLM 生成的安全方案编排脚本里，它以为脚本能直接落盘：

    await write("/tmp/pat7/sec_final_login_plan.md", revised)   // 第 35 行
    await write("/tmp/pat7/sec_design_login_plan.md", plan)     // 第 40 行

桥接层（`js_workflow.py` 的 bridge 模板）只注入
`phase / log / agent / batchAgents / parallel / $dag / pipeline / workflow / args / budget`，
**没有 write**。于是 Node 跑到第 40 行：

    [JS!] [Bridge] Error: ReferenceError: write is not defined
    编排完成但无结果: ReferenceError: write is not defined · 2 个 agent: 1 完成 / 1 失败

代价：839 秒 + 已跑完的 sec_design 结果全丢，`/tmp/pat7/` 一个文件都没有 ——
用户拿到的是「编排完成但无结果」+ 一段 Node 栈。而 lint 当时只看命名红线，
这类**幻觉 API** 一路绿灯，语法也是合法的（`node --check` 也拦不住）。

## 修法

`lint_workflow_script` 增加规则 e：把字符串/模板串内容抹掉后，检测代码里对
`write/read/write_file/read_file/writeFile/readFile/appendFile/mkdir/existsSync/readdir/require`
的调用，以及未 import 的 `fs.` 用法 → 违规，走既有的「打回重生成 → 仍错降级固定模板」路径。
同时 `WORKFLOW_CONTRACT_GUIDE` 补上 API 白名单，从源头减少幻觉。

## 守卫

- 真实 ⑦ 脚本片段 → 必须报违规，且违规文案指出「落盘交给 agent」
- prompt 文本里出现 `write_file`（正常写法）→ 不得误杀
- 脚本自己 `import fs from "node:fs"` 后用 `fs.writeFileSync` → 不得误杀
- 纯编排脚本（只有 agent/parallel/phase）→ 通过
"""
from core.multi_agent_v2.workflow.workflow_contract import (
    WORKFLOW_CONTRACT_GUIDE,
    lint_workflow_script,
)

# 真实 run 1793180894 的失败形态（最小复现）
_REAL_7_BROKEN = """
export const meta = { name: "安全方案审查", phases: [] }

export default async function () {
  const plan = await agent(`设计登录模块安全方案`, { label: "sec_design" })
  const audit = await agent(`审查上述方案漏洞: ${plan}`, { label: "sec_audit" })
  const revised = `${plan}\\n\\n【审查意见】${audit}`
  await write("/tmp/pat7/sec_final_login_plan.md", revised)
  await write("/tmp/pat7/sec_design_login_plan.md", plan)
  return revised
}
"""


def _all_text(violations):
    return "\n".join(violations)


def test_hallucinated_write_is_rejected():
    v = lint_workflow_script(_REAL_7_BROKEN)
    text = _all_text(v)
    assert v, "`await write(...)` 必须被生成期拒收（run 1793180894 回归）"
    assert "write" in text
    assert "agent" in text, "违规文案要指出「落盘交给 agent」，否则 LLM 不知道该怎么改"


def test_prompt_text_mentioning_write_file_is_not_flagged():
    """agent 的 prompt 里说「用 write_file 工具写入」是正常写法，不能误杀。"""
    script = """
export const meta = { name: "ok", phases: [] }

export default async function () {
  await agent(`请用 write_file 工具把结果写入 /tmp/x/a_设计.md`, { label: "a" })
  await agent(`用 read 工具读取上游产物，然后写 /tmp/x/b_报告.md`, { label: "b" })
}
"""
    assert lint_workflow_script(script) == [], lint_workflow_script(script)


def test_fs_with_explicit_import_is_not_flagged():
    """脚本自己 import 了 node:fs 就是合法用法（ESM 能真 import）。"""
    script = """
import fs from "node:fs"

export const meta = { name: "ok", phases: [] }

export default async function () {
  await agent(`写 /tmp/x/a_设计.md`, { label: "a" })
  fs.writeFileSync("/tmp/x/run.log", "done")
}
"""
    assert lint_workflow_script(script) == [], lint_workflow_script(script)


def test_fs_without_import_is_flagged():
    script = """
export const meta = { name: "bad", phases: [] }

export default async function () {
  await agent(`写 /tmp/x/a_设计.md`, { label: "a" })
  fs.writeFileSync("/tmp/x/run.log", "done")
}
"""
    text = _all_text(lint_workflow_script(script))
    assert "fs" in text, "没 import 的 fs.* 是幻觉 API，必须拒收"


def test_pure_orchestration_script_passes():
    script = """
export const meta = { name: "ok", phases: [] }

export default async function () {
  phase("收集")
  const a = await agent(`写 /tmp/x/a_数据.md`, { label: "a" })
  const b = await agent(`写 /tmp/x/b_数据.md`, { label: "b" })
  const both = await parallel([() => agent(`写 /tmp/x/c_1.md`, { label: "c1" })])
  return await agent(`汇总 ${a} ${b} ${both} 到 /tmp/x/final_报告.md`, { label: "final", isFinal: true })
}
"""
    assert lint_workflow_script(script) == [], lint_workflow_script(script)


def test_guide_documents_api_whitelist():
    """生成期 prompt 必须列出可用 API 并明确「没有 write」，从源头压降幻觉。"""
    assert "白名单" in WORKFLOW_CONTRACT_GUIDE
    assert "write" in WORKFLOW_CONTRACT_GUIDE
    assert "agent" in WORKFLOW_CONTRACT_GUIDE
