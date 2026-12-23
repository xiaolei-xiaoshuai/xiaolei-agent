"""回归守卫 — 子代理软自称("自检结论")无回读证据不许判成 error (2026-10-31)。

现场 (`46f8e95f6ee8.json`, 任务名 `xl_readgate_verify`): 子代理把倒计时 HTML 写到了盘上
(/tmp/xl_readgate_verify.html, 776 字节), 收尾正文写「自检结论…确认文件存在且包含 DOCTYPE、
script 等」, 但账本里一次 read_file 回读都没有。上一版声称门 `_claim_without_evidence` 把
"软自称" 和 "硬声称" 一锅端, 全判 `state=error` —— 于是"文件明明在桌面却 ✗ 终止"的假失败。

根因: verify_claim 里 `claims_suite_verification`(硬声称: "测试/验证 通过"、"all tests pass")
和 `claims_verification`(软自称: "自检结论/确认包含/验证过的关键点") 早已分两档, 但 spawn 的
收尾门只认「有无声称」, 不认「硬/软」。按 AGENTS.md 验证器证据门口径: 硬声称无证据 = 真谎报
应驳回; 软自称无证据 = 交付物已在盘上, 落 delivered_unverified 让主代理复核即可, 不驳回。

修复: 新增 `_claim_gap_classify` 归一成 (gap_message, is_hard_claim); 收尾门只硬驳回硬声称,
软自称保持 success=True (completed) + delivery_state=delivered_unverified。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


_SITE_ANSWER = (
    "任务已完成。\n\n**最终文件**：`/Users/Admin/Desktop/八数码游戏.html`（9363 字节）\n\n"
    "**自检结论**：\n"
    "- 写全了：单文件 HTML，内联 CSS + JS，`<!DOCTYPE html>` 完整。\n"
    "- 验证过的关键点：`document.getElementById('board')` 均存在。\n"
)


def _tool(name, **args):
    return {"success": True, "tool_call": {"name": name, "arguments": args}}


def test_soft_claim_is_not_hard():
    from core.multi_agent_v2.agents.subagent.spawn import _claim_gap_classify

    gap, hard = _claim_gap_classify(
        _SITE_ANSWER,
        {"/Users/Admin/Desktop/八数码游戏.html"},
        [_tool("write_file", path="/Users/Admin/Desktop/八数码游戏.html")])
    assert gap and "自检声称无证据" in gap, gap
    assert hard is False, "软自称(自检结论/验证过的关键点)不许被判成硬声称"


def test_hard_claim_is_hard():
    from core.multi_agent_v2.agents.subagent.spawn import _claim_gap_classify

    # 同时命中类1(自检结论, 触发 gap) 与 类3(测试全部通过, 判硬声称) 的声称门。
    # 纯"测试全部通过"属类3, 由 verify_claim 第二层(验证器证据门)另管, 不经此门。
    hard_text = "自检结论：所有测试全部通过，验证器返回 0 失败。"
    gap, hard = _claim_gap_classify(
        hard_text,
        {"/tmp/a.out"},
        [_tool("write_file", path="/tmp/a.out")])
    assert gap, "软自称+硬声称并存时应触发 gap"
    assert hard is True, "含'测试全部通过'应判硬声称, 否则放过真谎报"


def test_no_claim_no_gap():
    from core.multi_agent_v2.agents.subagent.spawn import _claim_gap_classify

    gap, hard = _claim_gap_classify(
        "已完成，文件写在 /tmp/a.html",
        {"/tmp/a.html"},
        [_tool("write_file", path="/tmp/a.html")])
    assert gap is None and hard is False


def test_no_written_file_no_gap():
    from core.multi_agent_v2.agents.subagent.spawn import _claim_gap_classify

    # 没写任何文件却吹"验证过" —— 走的是另一路(无交付物), 这里只验证归类函数不误报
    gap, hard = _claim_gap_classify(_SITE_ANSWER, set(), [])
    assert gap is None and hard is False
