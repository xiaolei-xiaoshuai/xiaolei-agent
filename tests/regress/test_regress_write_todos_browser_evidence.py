"""2026-11-29 write_todos「浏览器/网页操作类 todo 有任一成功工具记录即视为有产出」
回归守卫（现场 0d47ab51 实测报告 §6）。

根因：注册 APIKey 这类任务的交付物是**网页操作/token**，不是文件。内层在 ego
浏览器里点了注册、本轮有成功工具记录（execute_shell / 浏览器动作 / write_file
存 token），但 write_todos 的证据关联只认「写/跑型」，仍对 completed 的
「注册 APIKey」todo 打「未检测到产出」软提示 → 误导模型以为要另写交付物。

修法（tool_registry._TODO_BROWSER_INTENT_RE）：todo 文案命中浏览器/网页意图
（注册|登录|api key|apikey|浏览|网页|网站|点击|填写|验证码|cookie|token）时，
本轮有**任一成功工具记录**（控制面 write_todos/update_goal 自身除外）即视为
有产出，不再打软提示。写类型 todo（"写报告"）不命中此正则，旧严口径不变。

红线：
  - 浏览器意图 + 任一成功记录（非控制面）→ 不打"未检测到产出"；
  - 浏览器意图 + 零记录 → 仍打软提示（真没动作）；
  - 浏览器意图 + 仅控制面成功（write_todos/update_goal）→ 仍打软提示；
  - 写类型 todo（"写报告"）+ 仅 execute_shell 成功 → 仍打软提示（负例对照，
    写类型严口径不回归）。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import core.multi_agent_v2.tools.tool_registry as tr


def _ctx(tool_results=None):
    return SimpleNamespace(
        plan=[],
        _agent_claims_complete=False,
        _goal_progress_note="",
        tool_results=tool_results or [],
    )


def _rec(tool, success=True, **args):
    return {
        "tool_call": {"name": tool, "arguments": args},
        "success": success,
        "result": {"content": [{"text": "ok"}]},
    }


def _run(todos, tool_results):
    ctx = _ctx(tool_results)
    return asyncio.run(tr._handle_write_todos({"todos": todos}, ctx))


BROWSER_TODO = [
    {"content": "在 ego 浏览器注册魔塔社区拿免费的 APIKey", "status": "completed"}
]
WRITE_TODO = [{"content": "写季度周报", "status": "completed"}]


class TestBrowserIntentEvidence:
    def test_any_success_tool_suppresses_hint(self):
        """浏览器意图 + 任一非控制面成功记录 → 不打软提示。"""
        for rec in (
            _rec("execute_shell", command="open -a Safari"),
            _rec("write_file", path="~/Desktop/apikey.txt"),
            _rec("ego_browser_click", x=1, y=2),
        ):
            result = _run(BROWSER_TODO, [rec])
            assert "未检测到产出" not in result["data"], f"{rec['tool_call']['name']}: {result['data']}"

    def test_no_records_still_hint(self):
        """浏览器意图 + 零记录 → 仍打软提示（真没动作）。"""
        result = _run(BROWSER_TODO, [])
        assert "未检测到产出" in result["data"], result["data"]

    def test_control_plane_only_still_hint(self):
        """仅 write_todos/update_goal 自身成功不算产出 → 仍打软提示。"""
        recs = [
            _rec("write_todos", todos=[]),
            _rec("update_goal", action="progress", reason="…"),
        ]
        result = _run(BROWSER_TODO, recs)
        assert "未检测到产出" in result["data"], result["data"]

    def test_failed_record_does_not_count(self):
        """浏览器意图 + 只有**失败**记录 → 不算产出，仍打软提示。"""
        result = _run(BROWSER_TODO, [_rec("execute_shell", success=False, command="…")])
        assert "未检测到产出" in result["data"], result["data"]


class TestWriteTypeStillStrict:
    def test_write_report_with_shell_only_still_hint(self):
        """写类型 todo + 仅 execute_shell 成功（非写类证据）→ 硬拦（禁止声称完成）。"""
        result = _run(WRITE_TODO, [_rec("execute_shell", command="ls")])
        assert result["ok"] is False, result
        assert "禁止声称完成" in result["error"], result

    def test_write_report_with_matching_write_file_no_hint(self):
        """写类型 todo + 匹配 write_file 成功 → 无软提示（旧口径不变）。"""
        result = _run(
            [{"content": "写 季度周报.md", "status": "completed"}],
            [_rec("write_file", path="/Users/x/季度周报.md")],
        )
        assert "未检测到产出" not in result["data"], result["data"]


class TestBrowserIntentRegex:
    def test_intent_keywords_match(self):
        for s in [
            "注册 APIKey",
            "登录网站",
            "api key",
            "APIKEY",
            "浏览网页",
            "点击登录按钮",
            "填写表单",
            "输入验证码",
            "拿到 cookie",
            "复制 token",
        ]:
            assert tr._TODO_BROWSER_INTENT_RE.search(s), s

    def test_write_type_does_not_match(self):
        for s in ["写季度周报", "测试通过", "构建项目", "生成 报告.md"]:
            assert not tr._TODO_BROWSER_INTENT_RE.search(s), s
