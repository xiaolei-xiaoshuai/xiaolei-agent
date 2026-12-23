"""M1 主打印流人话化 — 回归守卫 (tests/regress)。

钉死 react_core.py 工具打印段"不再整段倾倒原始命令/dict 字面量"的行为:
  - 工具行走 events.args_summary (人话意图) + events.result_summary (结果摘要首行)
  - 长 execute_shell 命令默认折叠 ([展开] 标记), 不再裸拼 `command=…` 原文
  - 旧实现 `_args_preview` (裸 k=v 拼接) 不得再出现在 react_core.py 源码

完整用例在 tests/v2/test_react_core_tool_print.py, 本文件是 tests/regress 门禁。
"""
import core.multi_agent_v2.agents.react_core as rc
from core.multi_agent_v2.agents.subagent.events import args_summary, result_summary


def test_react_core_prints_via_summary_not_raw():
    """门禁: react_core.py 打印段必须调用 args_summary/result_summary,
    且不再保留旧 '_args_preview' 裸拼预览 — 防止 M1 回退。"""
    with open(rc.__file__, encoding="utf-8") as f:
        code = f.read()
    assert "args_summary(tool_name, arguments)" in code, \
        "react_core 打印段应调用 args_summary 出人话意图"
    assert 'result_summary(ok, result.get("result", ""))' in code, \
        "react_core 打印段应调用 result_summary 出结果摘要首行"
    assert "_args_preview" not in code, "旧 _args_preview 裸拼预览应已移除"


def test_shell_command_intent_collapses_long_raw():
    """长 execute_shell 命令: 人话意图取命令, 超长时截断, 不保留整段原文。"""
    cmd = ("curl -s -m 20 -H 'User-Agent: Mozilla/5.0' "
           "https://api.github.com/repos")
    intent = args_summary("execute_shell", {"command": cmd})
    assert intent, "execute_shell 人话意图不应为空"
    # 人话意图由 args_summary._clip 上限 80 字截断, 绝不整段倾倒
    assert len(intent) <= 80, f"人话意图应截断到 80 字内: {intent!r}"


def test_read_file_intent_has_no_dict_literal():
    args = {"path": "/Users/Admin/repos/xiaolei/README.md"}
    intent = args_summary("read_file", args)
    assert intent == "读 xiaolei/README.md", f"read_file 意图应取路径尾2段: {intent!r}"
    assert "{" not in intent and "}" not in intent, "不应出现 dict 字面量"


def test_result_summary_caps_and_fails():
    # 成功: 长结果压平截断到 _RESULT_CAP (C1: 120→300, 超 cap 加 " […已截]")
    from core.multi_agent_v2.agents.subagent.events import _RESULT_CAP
    s = result_summary(True, "line1\n" + "x" * 500)
    assert len(s) <= _RESULT_CAP + 10, f"result_summary 应截断到 _RESULT_CAP+标记: {len(s)}"
    assert s.endswith(" […已截]"), f"超 cap 应加截断标记: {s!r}"
    # 失败: 给出占位
    sf = result_summary(False, "")
    assert "失败" in sf, f"失败摘要应含'失败': {sf!r}"
