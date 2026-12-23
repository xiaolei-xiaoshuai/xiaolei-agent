"""回归守卫: 验证证据门必须认「.py 自测真跑过」这类证据

## 现场（2026-11-05 `/orchestrate 3` 斐波那契三件套真跑，run 1793846293）

三个节点（含 2 次 failover 重派，共 5 个会话）**每个**都收到两轮
`验证证据门: unbacked_claim → 纠正 1/2 … 2/2`，三次
`验证证据门拦截(verification_claim_unbacked)：注入纠正指令`，
另有 3 次软提示 `纠正 1/1`。而事实是：

- `fib_impl` 真跑了 `cd ~/Desktop/xl_ds_orch && python3 fib.py`，
  沙盒「✅ 执行成功(退出码 0)」，末行「全部 assert 校验通过 ✅」；
- 两个文档节点也各自跑了同一脚本核对文档里的预期输出；
- 收尾答复把整段输出原样贴了出来（`EXIT=0`）。

## 根因（两处口径没接上 .py 自测）

1. `is_verifier_command` 只认 pytest / verify.sh / run_tests.sh 一类**框架**命令，
   `python3 fib.py` 明确不在内（这是刻意设计：`python3 pipeline.py` 崩了也可能
   退出码 0）。于是 `latest_verification()` 返回 None → `fresh_pass` 永远 False。
2. `has_attached_pass_output` 只认 `N/N checks passed` / `all tests pass` /
   `N passed`，对「全部 assert 校验通过」「EXIT=0 / 退出码 0」这类**脚本自测
   通过标记**一概不认 → 明明贴了真实输出也算"没贴证据"。

3. 附带一类：文档节点的答复里引用了**我们自己的** postcondition 回执
   （`✅ 交付物验证通过！共 1371 字节，结构/语法有效。`），被当成模型自己的
   「验证通过」声称 —— 那是系统说的话，不是它自己的验证主张。

## 本文件钉住的行为

- 本会话写过带 `__main__` 的 .py 并在**最后一次写之后**真跑通过 → 声称有据，放行；
- 文档节点跑了**已存在**的 .py 自测脚本（盘上文件有 `__main__` 守卫）同样算证据；
- 贴出 `EXIT=0` / 「assert 校验通过」这类自测通过标记 → 算已附证据（和贴 pytest 输出同款）；
- 引用系统 postcondition 回执不算自测声称；
- 反面对照：只 `ls`、跑在写之前、跑红了、只有口头结论 → 一律照旧催/拦。

## 修法（不碰 is_verifier_command，failed/stale 判定语义不变）

- 新增「类 5」`_selftest_evidence_ok`：改动之后真跑通过一个 .py 自测脚本
  （本会话写过带 `__main__` 的交付物，或盘上已有带 `__main__` 守卫的脚本，
  `cd` 前缀解析相对路径）→ 声称有据，放行；
- `has_attached_pass_output` 补认 `EXIT=0` / `退出码 0` / `assert…通过` 标记
  （硬失败标记一票否决）；
- `_mask_system_echo` 把系统回执原文（交付物验证通过 / 结构、语法有效）
  在声称检测前抹掉。
"""
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.verify_claim import (  # noqa: E402
    claims_suite_verification,
    has_attached_pass_output,
    verification_issue,
)

_PY_OK = (
    "from functools import lru_cache\n"
    "\n"
    "@lru_cache(maxsize=None)\n"
    "def fib(n: int) -> int:\n"
    "    return n if n < 2 else fib(n - 1) + fib(n - 2)\n"
    "\n"
    "if __name__ == '__main__':\n"
    "    print('全部 assert 校验通过 ✅')\n"
)

_TASK_FIB = (
    "在 ~/Desktop/xl_ds_orch/ 目录下用 write_file 创建 fib.py。\n"
    "- 文件末尾必须有 if __name__ == \"__main__\": 自测块\n"
    "- 写完后用 bash 执行 `cd ~/Desktop/xl_ds_orch && python3 fib.py` 真跑一次"
)
_TASK_DOC = (
    "用 read_file 读取 fib.py 了解实现细节，"
    "然后用 write_file 创建 readme_doc_README.md，内容说明运行方式。"
)

_RUN_FIB_OK = (
    "◆ execute_shell · command=cd ~/Desktop/xl_ds_orch && python3 fib.py; echo \"EXIT=$?\"\n"
    "[沙盒] ✅ 执行成功(退出码 0)\n"
    "前 10 个斐波那契数 (fib(0)..fib(9)):\nfib(0) = 0\n\n"
    "全部 assert 校验通过 ✅\nEXIT=0\n"
)
_RUN_FIB_RED = (
    "Traceback (most recent call last):\n"
    "  File \"fib.py\", line 12, in <module>\n"
    "AssertionError: 前 10 项不匹配\n"
)


def _write(path, content="x"):
    return {
        "success": True,
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": content}},
        "result": {"content": [{"text": "✅ 已写入文件"}]},
    }


def _shell(command, text, success=True):
    return {
        "success": success,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": {"content": [{"text": text}]},
    }


def _ctx(results, task, answer=""):
    ctx = RunContext(task_description=task)
    ctx.tool_results = list(results)
    ctx.final_answer = answer
    return ctx


# ── 1. 本会话自己写的自带 __main__ 的 .py，跑通过 → 声称有据 ───────────

def test_own_selftest_run_backs_the_claim(tmp_path):
    target = tmp_path / "fib.py"
    target.write_text(_PY_OK, encoding="utf-8")
    ctx = _ctx(
        [
            _write(str(target), _PY_OK),
            _shell(f"cd {tmp_path} && python3 fib.py; echo \"EXIT=$?\"", _RUN_FIB_OK),
        ],
        _TASK_FIB,
        answer="完成。已写入 fib.py，并真跑 `python3 fib.py` 验证通过，输出已贴上。",
    )
    assert verification_issue(ctx, "") is None


# ── 2. 文档节点跑「已存在的」自测脚本，同样算证据 ─────────────────────

def test_upstream_selftest_run_backs_doc_node_claim(tmp_path):
    script = tmp_path / "fib.py"
    script.write_text(_PY_OK, encoding="utf-8")
    doc = tmp_path / "readme_doc_README.md"
    ctx = _ctx(
        [
            _write(str(doc), "# fib.py 使用说明\n运行方式：cd … && python3 fib.py\n"),
            _shell(f"python3 {script}", _RUN_FIB_OK),
        ],
        _TASK_DOC,
        answer="任务已完成。**验证输出**（真实执行 `python3 fib.py`，EXIT=0）已贴上。",
    )
    assert verification_issue(ctx, "") is None


def test_cd_relative_command_shape_from_live_run(tmp_path):
    """现场命令形态 `cd ~/Desktop/xl_ds_orch && python3 fib.py`（相对名 + cd 前缀）。"""
    script = tmp_path / "fib.py"
    script.write_text(_PY_OK, encoding="utf-8")
    ctx = _ctx(
        [
            _write(str(tmp_path / "readme_doc_README.md"), "# fib.py 使用说明"),
            _shell(f"cd {tmp_path} && python3 fib.py; echo \"EXIT=$?\"", _RUN_FIB_OK),
        ],
        _TASK_DOC,
        answer="文档已写好，运行方式核对过，自测输出校验通过（贴出上文）。",
    )
    assert verification_issue(ctx, "") is None


def test_plain_script_without_main_guard_is_not_evidence(tmp_path):
    """盘上没有 __main__ 守卫的普通脚本（服务/管道）跑成功 ≠ 验证证据。"""
    script = tmp_path / "pipeline.py"
    script.write_text("print('done')\n", encoding="utf-8")
    ctx = _ctx(
        [
            _write(str(tmp_path / "report.md"), "# report"),
            _shell(f"python3 {script}", "done"),
        ],
        _TASK_DOC,
        answer="已完成，验证通过。",
    )
    issue = verification_issue(ctx, "")
    assert issue and issue["kind"] == "unbacked_claim", issue


# ── 3. 贴了自测通过标记 = 已附证据 ───────────────────────────────────

def test_pasted_exit_zero_is_attached_evidence():
    assert has_attached_pass_output("跑完了：\n```\n全部 assert 校验通过 ✅\nEXIT=0\n```")
    assert has_attached_pass_output("自测输出：全部 assert 校验通过 ✅")
    assert has_attached_pass_output("命令退出码 0")


def test_failed_marker_beats_pasted_pass_line():
    assert not has_attached_pass_output(
        "AssertionError: 前 10 项不匹配\n全部 assert 校验通过 ✅"
    )


# ── 4. 引用系统 postcondition 回执 ≠ 自己的验证声称 ───────────────────

def test_system_postcondition_echo_is_not_a_claim():
    ctx = _ctx(
        [_write("/tmp/readme_doc_README.md", "# README\n运行方式见下")],
        _TASK_DOC,
        answer="系统校验结果：`✅ 交付物验证通过！共 1371 字节，结构/语法有效。`",
    )
    assert claims_suite_verification(ctx.final_answer) is True  # 字面确实含「验证通过」
    assert verification_issue(ctx, "") is None, "引用系统回执不该被当成自己的验证声称"


# ── 5. 反面对照：不该放行的照旧拦 ────────────────────────────────────

def test_claim_without_any_run_is_still_flagged(tmp_path):
    ctx = _ctx(
        [_write(str(tmp_path / "readme.md"), "# doc")],
        _TASK_DOC,
        answer="已完成，验证通过。",
    )
    issue = verification_issue(ctx, "")
    assert issue, "没有任何运行记录 + 口头声称 → 必须催证据"
    assert issue["kind"] == "unbacked_claim", issue
    # 语义迁移 (2026-11-21 P0-A, 测试未删): 旧断言 severity == "hard"。本场景
    # 会话零验证器族运行且任务无测试要求 → unbacked_claim 降 soft（轻推 1 次 +
    # 打标记放行, 不挂弹窗）—— 声称仍必须被点名（"still flagged" 语义不变,
    # 变的只是档位）。hard 档控制见
    # tests/regress/test_regress_verification_gate_no_verifier_soft.py
    # （任务要求跑测试 / 有验证器记录 / 验证器真红 → 照旧 hard / failed）。
    assert issue["severity"] == "soft", issue


def test_run_before_last_write_does_not_back_the_claim(tmp_path):
    target = tmp_path / "fib.py"
    target.write_text(_PY_OK, encoding="utf-8")
    ctx = _ctx(
        [
            _shell(f"python3 {target}", _RUN_FIB_OK),
            _write(str(target), _PY_OK),          # 跑完又改 → 证据过期
        ],
        _TASK_FIB,
        answer="已写入并真跑 python3 fib.py 验证通过。",
    )
    issue = verification_issue(ctx, "")
    assert issue, "跑在最后一次写之前 → 证据过期，仍要催"


def test_red_selftest_run_still_blocks(tmp_path):
    target = tmp_path / "fib.py"
    target.write_text(_PY_OK, encoding="utf-8")
    ctx = _ctx(
        [
            _write(str(target), _PY_OK),
            _shell(f"python3 {target}", _RUN_FIB_RED),
        ],
        _TASK_FIB,
        answer="已跑通，验证通过。",
    )
    issue = verification_issue(ctx, "")
    assert issue, "跑红了不能当验证通过"
    assert issue["kind"] in ("selftest_failed", "failed"), issue


def test_ls_only_still_flagged(tmp_path):
    ctx = _ctx(
        [_write(str(tmp_path / "a.md"), "# a"), _shell("ls -la", "a.md")],
        _TASK_DOC,
        answer="验证通过，测试通过。",
    )
    issue = verification_issue(ctx, "")
    assert issue and issue["kind"] == "unbacked_claim", issue
