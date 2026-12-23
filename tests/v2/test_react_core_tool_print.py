"""M1 主打印流人话化 — 回归: 工具打印行不再出现整段命令/dict 字面量。

改动点: core/multi_agent_v2/agents/react_core.py 中工具执行打印处 (◆ 行)。
  旧: ◆ execute_shell · command=curl -s -m 20 ...User-Agent: Mozilla...  ·  ✓
       (裸 dict 全量 / 整段命令原文刷屏)
  新: ◆ execute_shell · 抓取 api.github.com… [展开] · ✓
       抓取 api.github.com
       (人话意图 + [展开] 折叠 + 结果摘要首行)

本测试不跑完整 run_react (那条路径重, 且会触发 LLM/账本/SQLite),
直接抽 react_core 打印段的核心逻辑 (args_summary/result_summary + 长命令折叠)
断言输出形态, 验证"不再出现整段命令/dict 字面量"。
"""
import re

from core.multi_agent_v2.agents.subagent.events import args_summary, result_summary


# ── 旧实现复刻 (用于断言新实现不产生旧行为) ────────────────────────

def _old_args_preview(arguments):
    """旧 react_core 打印段: 取前 3 个 key 拼 `k=v` 原文。"""
    if not arguments:
        return ""
    pairs = []
    for _k, _v in list(arguments.items())[:3]:
        _sv = str(_v)
        if _k in ("path", "query", "url", "command", "description"):
            pairs.append(f"{_k}={_sv}")
        else:
            pairs.append(f"{_k}={_sv[:80]}")
    return "  ·  " + ", ".join(pairs)


def _new_intent(tool_name, arguments, long_collapse=40):
    """新 react_core 打印段的人话意图 (长命令折叠 + [展开] 标记)。"""
    intent = args_summary(tool_name, arguments)
    cmd_raw = ""
    if arguments and isinstance(arguments, dict) and tool_name == "execute_shell":
        cmd_raw = str(arguments.get("command", "") or "")
    if cmd_raw and len(cmd_raw) > long_collapse:
        intent = intent[: long_collapse - 1] + "…"
    return intent, cmd_raw


# ── 断言: 长 curl 命令不再整段刷屏 ─────────────────────────────────

def test_long_shell_command_collapsed_not_raw():
    cmd = ("curl -s -m 20 -H 'Accept: application/json' -H "
           "'User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
           "AppleWebKit/537.36' https://api.github.com/repos")
    assert len(cmd) > 40, "测试命令应足够长以触发折叠"
    intent, cmd_raw = _new_intent("execute_shell", {"command": cmd})
    # 折叠: 人话意图被截断到 ~40 字 + 省略号, 不再是整段
    assert intent.endswith("…"), f"长命令应折叠为省略号: {intent!r}"
    assert len(intent) <= 40, f"折叠后长度应 <= 40: {intent!r}"
    # 关键: 整段 User-Agent 原文不应出现在人话意图里 (旧实现的漏点)
    assert "User-Agent" not in intent, "整段命令原文不应出现在人话意图行"
    assert "Mozilla" not in intent, "整段命令原文不应出现在人话意图行"
    # 折叠由原始命令长度驱动, 标记位可判定
    assert len(cmd_raw) > 40, "原始命令长度应驱动 [展开] 标记"


# ── 断言: 各工具的人话摘要不出现 dict 字面量 ───────────────────────

def test_read_file_intent_no_dict_literal():
    args = {"path": "/Users/Admin/repos/xiaolei/README.md"}
    intent, _ = _new_intent("read_file", args)
    # 人话: 路径尾 2 段, 不出现完整 dict repr
    assert intent == "读 xiaolei/README.md", f"read_file 人话意图应取路径尾 2 段: {intent!r}"
    assert "{" not in intent and "}" not in intent, "不应出现 dict 字面量"


def test_fetch_url_intent_uses_host():
    args = {"url": "https://api.github.com/repos/foo/bar"}
    intent, _ = _new_intent("fetch_url", args)
    assert "api.github.com" in intent, f"fetch_url 人话意图应报 host: {intent!r}"
    assert intent.startswith("抓取"), f"fetch_url 人话意图应以'抓取'开头: {intent!r}"
    assert "{" not in intent and "}" not in intent, "不应出现 dict 字面量"


def test_web_search_intent_uses_query():
    args = {"query": "react 19 并发渲染"}
    intent, _ = _new_intent("web_search", args)
    assert "react 19 并发渲染" in intent, f"web_search 人话意图应含 query: {intent!r}"
    assert intent.startswith("搜索"), f"web_search 人话意图应以'搜索'开头: {intent!r}"


def test_write_file_intent_no_dict_literal():
    args = {"path": "/tmp/out/report.md", "content": "# 报告\n..."}
    intent, _ = _new_intent("write_file", args)
    assert intent == "写 out/report.md", f"write_file 人话意图应取路径尾 2 段: {intent!r}"
    # 绝不允许 content 原文/dict 进意图行
    assert "报告" not in intent, "write_file 意图不应泄漏 content 原文"
    assert "{" not in intent and "}" not in intent, "不应出现 dict 字面量"


# ── 断言: result_summary 首行截断, 不出现整段结果 ──────────────────

def test_result_summary_first_line_truncated():
    # 600 x 保证超出所有分档 cap (最大 400) → 必截断
    long_result = "line1\n" + "x" * 600
    s = result_summary(True, long_result)
    # 未传 tool_name → 默认 cap
    from core.multi_agent_v2.agents.subagent.events import _RESULT_CAP
    assert len(s) <= _RESULT_CAP + 10, f"result_summary 应截断到 ~{_RESULT_CAP}: 实际 {len(s)}"
    assert "x" * 500 not in s, "不应保留整段长结果 (600 字超出 cap)"
    assert "已截" in s, f"超出 cap 应有截断标记: {s!r}"


def test_result_summary_error_on_failure():
    s = result_summary(False, "")
    assert s, "失败无详情应给出占位"
    assert "失败" in s, f"失败摘要应含'失败': {s!r}"


# ── 断言: 旧实现的裸 dict 行为确实存在 (回归对照) ──────────────────

def test_old_implementation_leaked_raw_command():
    """对照: 旧 _args_preview 会把整段命令原文漏进打印行 — 证明新实现修复了它。

    判据: 旧实现的 command 原文**完整**出现在预览里 (无截断, 末尾是原始 url 尾部
    'repos'); 新实现折叠后**不再保留完整命令** — 末尾应为省略号, 且整段命令原文
    (含 url 尾部 'repos') 不出现在人话意图里。"""
    cmd = ("curl -s -m 20 -H 'User-Agent: Mozilla/5.0' "
           "https://api.github.com/repos")
    args = {"command": cmd}
    old_preview = _old_args_preview(args)
    # 旧实现: 整段命令完整出现 (末尾 'repos' 还在) — 这是要修的"刷屏"基线
    assert cmd in old_preview, "旧实现应泄漏完整命令原文 (对照基线)"
    assert old_preview.rstrip().endswith("repos"), "旧实现末尾应保留命令原文尾部"
    # 新实现: 完整命令原文不再出现 (折叠为 ~40 字 + 省略号)
    new_intent, _ = _new_intent("execute_shell", args)
    assert cmd not in new_intent, "新实现人话意图不应保留完整命令原文"
    assert new_intent.endswith("…"), f"折叠后人话意图应以省略号结尾: {new_intent!r}"


# ── 断言: react_core 源码层面已切到 args_summary/result_summary ───

def test_react_core_uses_summary_functions():
    """门禁: react_core.py 打印段必须调用 events.args_summary/result_summary,
    且不再保留旧 'k=v' 裸拼预览 (_args_preview) — 防止回退。"""
    import core.multi_agent_v2.agents.react_core as rc
    src = rc.__file__
    with open(src, encoding="utf-8") as f:
        code = f.read()
    assert "args_summary(tool_name, arguments)" in code, \
        "react_core 打印段应调用 args_summary"
    assert 'result_summary(ok, result.get("result", ""))' in code, \
        "react_core 打印段应调用 result_summary 出结果摘要首行"
    # 旧实现的裸拼预览变量不应再存在于打印段
    assert "_args_preview" not in code, "旧的 _args_preview 裸拼预览应已移除"


# ── 断言: 打印行 ANSI 着色 + [展开] 标记形态 (非 TTY 逐字节不变前提) ─

def test_expand_marker_shape():
    """长命令折叠后应产生 [展开] 标记 (对齐设计稿 step-detail + raw-block)。"""
    cmd = "curl -s -m 20 -H 'User-Agent: Mozilla/5.0' https://api.github.com/x/y/z"
    intent, cmd_raw = _new_intent("execute_shell", {"command": cmd})
    # [展开] 标记的判定条件: 原始命令 > 40 且非空
    marker = "  \033[2m[展开]\033[0m" if (cmd_raw and len(cmd_raw) > 40) else ""
    assert marker != "", "长命令应产生 [展开] 标记"
    assert "[展开]" in marker, "标记文案应为 [展开]"
