"""回归守卫 — 子代理「写了文件但没自检」不许被说成「✗ 未完成」(2026-10-31)。

用户现场 (三张截图 + 原话「怎么还有这个问题」之后的一轮):
    子代理 69s 结束, 流水里只有 **2 个工具** (`write_file` 9363 字符 + `update_goal`),
    一次 `read_file` / `execute_shell` 都没有。任务第 6 条明确要求
    「写完后回读验证文件存在且内容完整」, 它的收尾正文却写
    「**自检结论**…**验证过的关键点**: `document.getElementById('board')` …均存在」。
    终态被判定线拦成 `✗ [general ✗终止] 读取不完整 …`, 可**文件确实在桌面**,
    用户看到 ✗ 只会以为白干一场; 主代理随后自己 `execute_shell` 验过才敢说完成。

两处缺陷 (都已修):
  A. 呈现 — 交付物已落盘、只缺自检时, 旧渲染只有"✓完成 / ✗终止"两档。
     `spawn` 现在给这种收尾打 `delivery_state = "delivered_unverified"`,
     RESULT 事件与卡片透出 `delivery`, 渲染层画 `⚠ 已交付·缺自检`。
  B. 拦法 — `verify_claim` 的「已验证」声称正则只认"已验证/验证通过"等老措辞,
     「自检结论」「验证过的关键点」全漏网 → 声称门不催, 最后靠"读取完整性"
     旁路兜底。现在补齐中文过去式声称 (+否定前缀守卫), 由同一份单源门先催真验证;
     `spawn` 侧再用同一份判定 (`claims_verification` + `_check_deliverable_verified`)
     如实落「自检声称无证据」。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# 用户现场原话 (子代理收尾正文, 逐字取自 session 05e7ee0fe8df 的消息表)
_SITE_ANSWER = (
    "任务已完成。\n\n**最终文件**：`/Users/Admin/Desktop/八数码游戏.html`（9363 字节）\n\n"
    "**自检结论**：\n"
    "- 写全了：单文件 HTML，内联 CSS + JS（严格模式），`<!DOCTYPE html>` 完整，"
    "9 格棋盘 DOM 动态构建，无占位符/TODO。\n"
    "- 验证过的关键点：\n"
    "  - `document.getElementById('board')` / `canMove` / `isSolved`（win 判定）"
    "/ 打乱与统计函数均存在；\n"
)


def _tool(name, **args):
    return {"success": True, "tool_call": {"name": name, "arguments": args}}


# ── 1. 声称识别: 现场原话必须被认出来 (上一版漏掉了) ────────────────────────

def test_site_answer_counts_as_verification_claim():
    from core.multi_agent_v2.agents.verify_claim import claims_verification

    assert claims_verification(_SITE_ANSWER), "「自检结论/验证过的关键点」是验证声称, 不许漏网"


@pytest.mark.parametrize("text", [
    "自检通过，8 个数字块都在",
    "已核对文件内容完整",
    "回读验证过了",
    "核对过的关键函数均存在",
])
def test_other_past_tense_claims_recognized(text):
    from core.multi_agent_v2.agents.verify_claim import claims_verification

    assert claims_verification(text), text


@pytest.mark.parametrize("text", [
    "没有验证过，还没跑",
    "未核对，稍后再看",
    "不打算自检了",
    "应该没问题",
    "这是分析结果",
])
def test_negation_and_uncertainty_are_not_claims(text):
    """如实说"没验证"不该被倒过来要求"去验证" —— 也不是声称。"""
    from core.multi_agent_v2.agents.verify_claim import claims_verification

    assert not claims_verification(text), text


# ── 2. spawn 侧判定: 声称 + 没观察过交付物 → 事实陈述 ──────────────────────

def test_claim_without_evidence_flagged():
    from core.multi_agent_v2.agents.subagent.spawn import _claim_without_evidence

    msg = _claim_without_evidence(
        _SITE_ANSWER, {"/Users/Admin/Desktop/八数码游戏.html"},
        [_tool("write_file", path="/Users/Admin/Desktop/八数码游戏.html")])
    assert msg and "自检声称无证据" in msg, msg
    assert "八数码游戏.html" in msg, "要指名道姓说哪个文件没验"


def test_claim_with_real_readback_passes():
    from core.multi_agent_v2.agents.subagent.spawn import _claim_without_evidence

    tools = [_tool("write_file", path="/tmp/a.html"),
             _tool("read_file", path="/tmp/a.html")]
    assert _claim_without_evidence(_SITE_ANSWER, {"/tmp/a.html"}, tools) is None


def test_claim_with_shell_probe_passes():
    """子代理常用 `head -c 300 x.html` 代替 read_file —— 也算观察过。"""
    from core.multi_agent_v2.agents.subagent.spawn import _claim_without_evidence

    tools = [_tool("write_file", path="/tmp/a.html"),
             _tool("execute_shell", command="ls -la /tmp/a.html; head -c 300 /tmp/a.html")]
    assert _claim_without_evidence(_SITE_ANSWER, {"/tmp/a.html"}, tools) is None


def test_no_claim_no_flag():
    """没吹"验证过"就不该被标记 (写文件直接收尾是常态, 不误伤)。"""
    from core.multi_agent_v2.agents.subagent.spawn import _claim_without_evidence

    assert _claim_without_evidence(
        "已完成，文件写在 /tmp/a.html", {"/tmp/a.html"},
        [_tool("write_file", path="/tmp/a.html")]) is None


def test_no_written_files_no_flag():
    from core.multi_agent_v2.agents.subagent.spawn import _claim_without_evidence

    assert _claim_without_evidence(_SITE_ANSWER, set(), []) is None


# ── 3. 呈现: RESULT 事件透出 delivery ──────────────────────────────────────

def test_result_event_carries_delivery_flag():
    from core.multi_agent_v2.agents.subagent.events import (
        AgentEvent, AgentEventBus, EventKind)

    bus = AgentEventBus()
    bus.reset()
    bus.publish(AgentEvent(kind=EventKind.RESULT, agent_sid="sid1",
                           agent_label="general", agent_task="八数码",
                           ts=1000.0, data={
                            "success": False, "state": "error",
                            "error": "自检声称无证据: …",
                            "files": ["/Users/Admin/Desktop/八数码游戏.html"],
                            "delivery": "delivered_unverified"}))
    card = {c["sid"]: c for c in bus.agents()}["sid1"]
    assert card["delivery"] == "delivered_unverified"
    assert card["success"] is False


# ── 4. 呈现: 落定行画 ⚠ 已交付·缺自检, 不画 ✗终止 ────────────────────────

def _view(now=1000.0):
    from cli.stream_view import StreamView

    return StreamView(out=None, bus=object(), now=lambda: now)


def test_compose_result_delivered_unverified():
    v = _view()
    line = v._compose_result({
        "success": False, "delivery": "delivered_unverified",
        "error": "自检声称无证据: …", "files": ["/Users/Admin/Desktop/八数码游戏.html"],
        "tools_done": 2, "first_ts": 940.0}, "sid1")
    plain = line.replace("\033[0m", "")
    assert "已交付·缺自检" in plain, plain
    assert "✗终止" not in plain, "交付物在盘上却画 ✗终止 = 告诉用户白干了"
    assert "八数码游戏.html" in plain, "要给出交付物路径"
    assert "自检声称无证据" in plain, "缺口原因照旧要给"


def test_compose_result_plain_failure_still_red_x():
    """没有交付物的真失败不许被美化。"""
    v = _view()
    line = v._compose_result({
        "success": False, "error": "子代理超时", "files": [],
        "tools_done": 1, "first_ts": 900.0}, "sid1")
    plain = line.replace("\033[0m", "")
    assert "✗终止" in plain and "已交付" not in plain, plain


# ── 5. 呈现: 聚焦窗口同款文案 ─────────────────────────────────────────────

class _FakeBus:
    def __init__(self, card):
        self.card = card

    def agents(self, running_only=False):
        return [dict(self.card)]

    def drain_recent(self, limit=50, agent_sid=""):
        return []


def test_focus_view_mark_delivered_unverified():
    from cli import focus_view

    lines = focus_view.focus_lines(_FakeBus({
        "sid": "sid1", "label": "general", "task": "八数码", "state": "error",
        "success": False, "error": "自检声称无证据: …",
        "files": ["/Users/Admin/Desktop/八数码游戏.html"],
        "delivery": "delivered_unverified", "last_ts": 1000.0}),
        "sid1", width=88, now=1000.0)
    text = "\n".join(lines)
    assert "已交付" in text and "缺自检" in text, text
    assert "✗ 未完成" not in text, "交付物在盘上不许写未完成"


def test_focus_view_mark_real_failure_kept():
    from cli import focus_view

    lines = focus_view.focus_lines(_FakeBus({
        "sid": "sid1", "label": "general", "task": "八数码", "state": "error",
        "success": False, "error": "子代理硬超时", "files": [],
        "last_ts": 1000.0}), "sid1", width=88, now=1000.0)
    text = "\n".join(lines)
    assert "✗ 未完成" in text, text
