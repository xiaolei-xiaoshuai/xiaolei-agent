"""回归守卫: ③ 复杂 DAG 型 Pattern 不许被「禁止串行」硬规则推翻 (2026-11-02 cli.py 实跑)。

## 现场 (cli.py `/orchestrate 2 在 ~/Desktop/cli_probe/ 产出两个文件 ...`)

日志第 8 行老老实实打印：

```
使用 Pattern ②: 串行流水线（前一步输出传给后一步）
```

`_forced_pattern="2"` 也确实传到 `_llm_write_workflow`（转成 ② 后注入 ② 模板）。
但拼 prompt 时**无条件**追加了一句：

```
独立模块必须用 parallel() 并行，禁止串行。
```

这句话与 ② 模板直接冲突。生成结果：

```
[JS] [Phase] === 并行生成 ===
[JS] [Parallel] Starting 2 tasks...
```

（还为了满足 `isFinal` 硬塞了一个 `confirm_done` 收尾节点，白烧 78s。）
用户明确点了「② 串行流水线」，拿到的是并行脚本 —— 前一步输出根本传不过去。

## 修法

顺序规则按 Pattern 类型分流（单一来源 `_pattern_order_rule`）：

- 串行型（③ 复杂 DAG 拓扑 —— 有数据依赖）→ 要求「有数据依赖的步骤必须串行」；
- 其余（① 纯并行）→ 保持「独立模块必须并行，禁止串行」。

模板里出现「串行 / 迭代 / →验证」字样也算串行型（防编号表与模板漂移）。
现在系统只保留 ①（纯并行）和 ③（复杂 DAG）两种 Pattern；串行型收敛到 ③（DAG 有数据依赖，
需串行；并可并行处理独立分支）。

"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from cli.handlers.chat_handler import (  # noqa: E402
    _compose_workflow_prompt,
    _pattern_order_rule_rule as _pattern_order_rule,
)

_SERIAL = ("③",)
_PARALLEL = ("①",)

_TEMPLATE = (
    "### ③ 复杂 DAG 拓扑（部分依赖 + 部分并行）\n\n```js\nconst a = await agent('设计')\n"
    "const b = await agent('实现 ' + a)\n```\n"
)


# ── 1. 规则本身按 Pattern 分流 ────────────────────────────────────────

def test_serial_patterns_get_serial_rule():
    for p in _SERIAL:
        rule = _pattern_order_rule(p)
        assert "禁止串行" not in rule, f"Pattern {p} 是串行型，不能注入「禁止串行」: {rule}"
        assert "串行" in rule, f"Pattern {p} 必须要求按依赖顺序串行: {rule}"


def test_parallel_patterns_keep_parallel_rule():
    for p in _PARALLEL:
        rule = _pattern_order_rule(p)
        assert "禁止串行" in rule, f"Pattern {p} 是并行型，必须要求并行: {rule}"


def test_rule_also_follows_template_wording():
    """编号表漏了但模板正文写着串行 → 按模板判（防两处漂移）。"""
    rule = _pattern_order_rule("③", "### ③ 串行变体\n前一步输出传给后一步")
    assert "禁止串行" not in rule


# ── 2. 拼出来的 prompt 不许自相矛盾 ──────────────────────────────────

def test_serial_pattern_prompt_has_no_forbid_serial_rule():
    prompt = _compose_workflow_prompt(
        matched_pattern="③", extracted=_TEMPLATE,
        base_template="TASK: {{task}}", task="两个文件依次产出",
    )
    assert "禁止串行" not in prompt, prompt[:500]
    assert "③" in prompt and "串行" in prompt


def test_parallel_pattern_prompt_still_forbids_serial():
    prompt = _compose_workflow_prompt(
        matched_pattern="①", extracted="### ① 纯并行\n```js\nexport default async function(){}\n```",
        base_template="TASK: {{task}}", task="三个源并行搜",
    )
    assert "禁止串行" in prompt


def test_prompt_without_template_still_uses_pattern_rule():
    prompt = _compose_workflow_prompt(
        matched_pattern="③", extracted="", base_template="TASK: {{task}}", task="串行流水线",
    )
    assert "禁止串行" not in prompt
    assert "串行" in prompt
