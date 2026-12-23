"""回归守卫: 只「描述上游脚本怎么用」的节点，不许被逼去跑那个脚本

## 现场（2026-11-05 `/orchestrate 3` 斐波那契三件套真跑，run 1793846293）

三个节点的任务：

1. `fib_impl` —— 写 `fib.py`（含 `__main__` 自测，跑一次）
2. `readme_doc` —— 写 README，内容里要有「运行方式：`cd ~/Desktop/xl_ds_orch && python3 fib.py`」
3. `index_summary` —— 写 index，参考 README 正文

`readme_doc` / `index_summary` 两个**文档节点**各自被判
`收尾契约未满足，success=False: 尚未运行任务要求的测试: fib.py`，各触发一次
`契约/验证类失败 → failover 重派 (1/1)`，白烧一次派发（≈30s/节点）。

## 根因

`_extract_selftest_script_commands` 的判据只有「运行动词 + .py + 附近有 自测/验证 语义」，
它分不清两种语义：

- **本节点要写这个脚本** → 「写完运行 python3 sort2.py 自测」= 本节点必须跑；
- **本节点只是在文档里写「运行方式」** → 「运行方式：`cd … && python3 fib.py`」
  ＋ 下一行「自测说明（… assert 校验）」落在 60 字窗口内 → 被当成测试要求。

同一段 prompt 里「描述」和「要求」字面完全一样，只靠正则分不开。

## 修法

判定放在**评估层**（`evaluate_completion_contract`）：`py-script` 族的测试命令，
只有脚本**是本节点的交付物**（命中 `extract_expected_write_paths` 的写入意图，
或本 run 里真的 `write_file` 过同 basename 的文件）才强制跑。

- 提取层 `extract_required_test_commands` 不变（它拿不到写入上下文，
  也仍要服务「主代理任务：写 a.py 并真跑 a.py」）；
- 保守方向：不拥有 → 不强制（宁缺勿误杀）。预存脚本的「跑一下验证」不再逼节点跑，
  这条由 `verify_claim` 的验证器证据门 + 自测门兜底。
"""
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.completion_contract import (  # noqa: E402
    evaluate_completion_contract,
    extract_required_test_commands,
)

# ── 现场 prompt（run 1793846293 的 workflow.js 原文节选）─────────────────

_FIB_NODE = """在 ~/Desktop/xl_ds_orch/ 目录下用 write_file 创建 fib.py。
要求：
- 实现 fib(n) 递归版，带缓存（functools.lru_cache 或手动 dict 缓存均可）
- 文件末尾必须有 if __name__ == "__main__": 自测块
- 自测块运行后打印前 10 个斐波那契数（fib(0)..fib(9)），并用 assert 校验结果正确
- 写完后用 bash 执行 `cd ~/Desktop/xl_ds_orch && python3 fib.py` 真跑一次，确认输出正确、assert 通过
产物路径：~/Desktop/xl_ds_orch/fib.py"""

_README_NODE = """用 read_file 读取 ~/Desktop/xl_ds_orch/fib.py 了解实现细节，
然后用 write_file 创建 ~/Desktop/xl_ds_orch/readme_doc_README.md。
内容需说明：
- fib.py 的用途（递归版斐波那契，带缓存）
- fib(n) 函数签名与返回值
- 运行方式：`cd ~/Desktop/xl_ds_orch && python3 fib.py`
- 自测说明（打印前 10 个斐波那契数并 assert 校验）
产物路径：~/Desktop/xl_ds_orch/readme_doc_README.md"""

_INDEX_NODE = """用 read_file 读取 ~/Desktop/xl_ds_orch/readme_doc_README.md 确认内容，
然后用 write_file 创建 ~/Desktop/xl_ds_orch/index_summary_index.md。
内容需汇总以下两份文件的绝对路径与一句话用途：
- /Users/<user>/Desktop/xl_ds_orch/fib.py —— 递归版带缓存的斐波那契实现，含 __main__ 自测
- /Users/<user>/Desktop/xl_ds_orch/readme_doc_README.md —— fib.py 的用法与运行说明
（请用 bash 执行 `echo $HOME` 获取真实家目录，拼出绝对路径）
参考 README 内容：已创建 README。
# fib.py 使用说明
## 用途
递归版斐波那契，带记忆化缓存。
## 运行方式
`cd ~/Desktop/xl_ds_orch && python3 fib.py`
## 自测说明
运行后打印前 10 个斐波那契数并 assert 校验，通过后打印「全部 assert 校验通过」。
产物路径：~/Desktop/xl_ds_orch/index_summary_index.md"""


def _wrote(path, content="x"):
    return {
        "success": True,
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": content}},
        "result": "✅ 已写入文件",
    }


def _shell(command, text="ok"):
    return {
        "success": True,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": {"content": [{"text": text}]},
    }


# ── 1. 文档节点：只描述用法，不算测试要求 ────────────────────────────

def test_doc_node_documenting_upstream_script_is_not_required_to_run_it():
    """现场：readme_doc 节点没跑 fib.py 也必须判 ok（它只负责写 README）。"""
    results = [
        _wrote("~/Desktop/xl_ds_orch/readme_doc_README.md", "# fib.py 使用说明"),
        _shell("ls -l ~/Desktop/xl_ds_orch", "fib.py"),
    ]
    ev = evaluate_completion_contract(_README_NODE, results)
    assert ev["required_tests"] == [], ev
    assert ev["missing_tests"] == [], ev
    assert ev["ok"] is True, ev["detail"]


def test_index_node_inheriting_upstream_usage_line_is_not_required_to_run_it():
    """现场：index_summary 参考了 README 正文（里面有运行方式），同样不该被逼跑。"""
    results = [
        _wrote("~/Desktop/xl_ds_orch/index_summary_index.md", "| 路径 | 用途 |"),
    ]
    ev = evaluate_completion_contract(_INDEX_NODE, results)
    assert ev["required_tests"] == [], ev
    assert ev["ok"] is True, ev["detail"]


def test_extraction_still_sees_the_script_so_we_did_not_weaken_detection():
    """提取层口径不变（只是评估层按「归谁所有」过滤）。"""
    assert any("fib.py" in c for c in extract_required_test_commands(_README_NODE))


def test_fib_node_that_writes_and_runs_the_script_is_ok():
    results = [
        _wrote("~/Desktop/xl_ds_orch/fib.py", "if __name__ == '__main__':\n    print('ok')\n"),
        _shell("cd ~/Desktop/xl_ds_orch && python3 fib.py", "全部 assert 校验通过 ✅\nEXIT=0"),
    ]
    ev = evaluate_completion_contract(_FIB_NODE, results)
    assert ev["ok"] is True, ev["detail"]


# ── 2. 反面对照：本节点自己写这个脚本 → 仍然强制跑 ────────────────────

def test_node_owning_the_script_must_still_run_it():
    task = "创建 ~/Desktop/probe2/sort2.py（含 __main__ 自测，运行 python3 sort2.py 验证）。"
    ev = evaluate_completion_contract(task, [_wrote("~/Desktop/probe2/sort2.py")])
    assert ev["required_tests"], ev
    assert ev["missing_tests"], "自己写的脚本没跑 → 必须判缺"
    assert ev["ok"] is False


def test_ownership_survives_path_spelling_difference():
    """任务写绝对路径、测试命令写相对名（或反过来）→ 认同一份，仍然强制。"""
    task = "创建 ~/Desktop/probe2/sort3.py，含 __main__ 自测，运行 python3 ./sort3.py 验证。"
    ev = evaluate_completion_contract(task, [_wrote("~/Desktop/probe2/sort3.py")])
    assert ev["missing_tests"], ev


def test_preexisting_script_is_not_forced_on_a_node_that_does_not_write_it():
    """预存脚本「跑一下验证」不再逼本节点跑（保守方向，宁缺勿误杀）。"""
    task = "分析仓库结构，最后运行 python3 scripts/check_deps.py 验证依赖。"
    ev = evaluate_completion_contract(task, [_shell("ls -la", "README.md")])
    assert ev["required_tests"] == [], ev
    assert ev["ok"] is True, ev["detail"]


def test_generic_pytest_requirement_is_untouched_by_the_filter():
    """非 py-script 族（pytest）不受归属过滤影响。"""
    task = "改完代码后运行测试，确认没有回归。"
    ev = evaluate_completion_contract(task, [_shell("ls -la", "README.md")])
    assert ev["required_tests"] == ["pytest"], ev
    assert ev["missing_tests"] == ["pytest"], ev
