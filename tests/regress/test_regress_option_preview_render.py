"""P0-1 方案选项带 preview/diff — 回归守卫 (2026-11-10)。

守卫对象:
  - core/multi_agent_v2/agents/clarification_options.py
    ① 老格式 (无预览标记) 零变化: options 只有 label + description, 无 preview 键
    ② 行内「（预览 diff）」+ 缩进 diff 体 → 解析出 {"label","description","preview"}
    ③ 行内「（预览）」+ fenced 代码块 → preview.kind = fence 语言 / 显式标记
    ④ <!-- preview: kind --> HTML 注释 + fenced → 同 ③; 块内顶格说明行进 description
    ⑤ 无标记选项不崩 / 空预览体无 preview 键 / 预览字符超上限截断
  - cli/popups.py
    ⑥ _normalize 透传 preview 键; 老调用 (List[str] / 无 preview dict) 行为不变
    ⑦ 渲染红线: _print_option_preview / render_preview 只读内存快照, 不 open / 不 subprocess
    ⑧ 非 TTY 编号兜底: 选中带 preview 的项 → 打印预览 + 确认回路 (y→label, n→None)
    ⑨ allow_custom: 编号兜底选「自定义」→ 返回用户输入文本

老调用契约 (跨期红线 ③): select_option(question, [str, ...]) 返回 label 字符串,
无 preview 时确认回路语义与 P0-1 前一致 (本文件 ⑥⑧ 钉住)。
2026-11-15 起 allow_custom 默认翻 True: 老调用自动带「其他」行 (编号兜底 total+1),
要复现 P0-1 前逐字节行为需显式 allow_custom=False。
"""
import builtins
import subprocess
from unittest import mock

import pytest

# ── ① 老格式零变化 ────────────────────────────────────────────────────────────


def test_old_format_options_have_no_preview_key():
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    text = (
        "需要您的确认：\n\n请确认要执行哪种方式：\n"
        "1. 只读分析，不改任何文件\n"
        "2. 直接修改代码并提交"
    )
    _, options = parse_numbered_options(text)
    assert options == [
        {"label": "1. 只读分析，不改任何文件", "description": ""},
        {"label": "2. 直接修改代码并提交", "description": ""},
    ]


# ── ② 行内 diff 标记 ──────────────────────────────────────────────────────────


def test_inline_diff_marker_parses_preview():
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    text = (
        "选个方案:\n"
        "1. 直接改文件（预览 diff）\n"
        "  --- a/main.py\n"
        "  +++ b/main.py\n"
        "  -old()\n"
        "  +new()\n"
        "2. 只读分析"
    )
    _, options = parse_numbered_options(text)
    assert options[0]["label"] == "1. 直接改文件"
    assert options[0]["preview"]["kind"] == "diff"
    assert "+new()" in options[0]["preview"]["text"]
    assert "--- a/main.py" in options[0]["preview"]["text"]
    assert "预览" not in options[0]["label"]
    assert "preview" not in options[1]


# ── ③ 行内标记 + fenced 代码块 ───────────────────────────────────────────────


def test_inline_marker_with_fenced_block():
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    text = (
        "方案:\n"
        "1. 加个脚本（预览 python）\n"
        "  ```python\n"
        "  print('hello')\n"
        "  ```\n"
        "2. 不加"
    )
    _, options = parse_numbered_options(text)
    assert options[0]["preview"]["kind"] == "python"
    assert "print('hello')" in options[0]["preview"]["text"]
    assert "```" not in options[0]["preview"]["text"]
    assert "preview" not in options[1]


def test_bare_inline_marker_defaults_to_fence_lang_or_diff():
    """裸「（预览）»: 跟 fenced 块 → kind = fence 语言; 跟缩进 diff → kind = diff。"""
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    text = (
        "选:\n"
        "1. 甲（预览）\n"
        "  ```sh\n"
        "  echo hi\n"
        "  ```\n"
        "2. 乙（预览）\n"
        "  -x\n"
        "  +y\n"
        "3. 丙"
    )
    _, options = parse_numbered_options(text)
    assert options[0]["preview"]["kind"] == "sh"
    assert options[1]["preview"]["kind"] == "diff"
    assert "-x" in options[1]["preview"]["text"]
    assert "preview" not in options[2]


# ── ④ HTML 注释标记 ───────────────────────────────────────────────────────────


def test_html_comment_marker():
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    text = (
        "方案:\n"
        "1. 方案A\n"
        "   <!-- preview: diff -->\n"
        "   ```\n"
        "   +x\n"
        "   ```\n"
        "顶格说明行\n"
        "2. 方案B"
    )
    _, options = parse_numbered_options(text)
    assert options[0]["preview"]["kind"] == "diff"
    assert options[0]["description"] == "顶格说明行"
    assert "preview" not in options[1]


# ── ⑤ 边界 ────────────────────────────────────────────────────────────────────


def test_preview_char_cap_truncation():
    from core.multi_agent_v2.agents.clarification_options import (
        parse_numbered_options, _PREVIEW_MAX_CHARS, _PREVIEW_CAP_MARK)

    # indented-diff 收集器要求缩进行; 2 万行 "  x" ≈ 6 万字符 > 2 万上限
    body_lines = "\n".join("  x" for _ in range(_PREVIEW_MAX_CHARS // 2 + 500))
    text = "选:\n1. A（预览 diff）\n" + body_lines + "\n2. B\n"
    _, options = parse_numbered_options(text)
    assert options[0]["preview"]["text"].endswith(_PREVIEW_CAP_MARK)
    assert len(options[0]["preview"]["text"]) <= _PREVIEW_MAX_CHARS + len(_PREVIEW_CAP_MARK) + 20


def test_empty_preview_body_yields_no_preview_key():
    """标记后没有预览体 (直接下一编号行) → preview 键不出现, 不崩。"""
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    _, options = parse_numbered_options("选:\n1. A（预览 diff）\n2. B\n")
    assert "preview" not in options[0]
    assert options[0]["label"] == "1. A"


def test_fewer_than_two_options_still_empty():
    """老契约: 不足 2 条编号行 → options=[] (预览解析不得破坏这条门)。"""
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    q, options = parse_numbered_options(
        "选:\n1. A（预览 diff）\n  +x\n2.\n")
    # "2." 空文本 → \S 不匹配, 只有 1 条编号行 → 不弹窗
    assert options == []


# ── ⑥ _normalize 透传 preview ────────────────────────────────────────────────


def test_normalize_passes_preview_through():
    from cli.popups import _normalize

    norm = _normalize([
        "纯字符串",
        {"label": "带预览", "description": "d", "preview": {"kind": "diff", "text": "+1"}},
        {"label": "空预览", "description": "", "preview": None},
    ])
    assert norm[0] == {"label": "纯字符串", "description": ""}
    assert "preview" not in norm[0]
    assert norm[1]["preview"] == {"kind": "diff", "text": "+1"}
    assert "preview" not in norm[2]


# ── ⑦ 渲染红线: 只读内存, 不 open / 不 subprocess ────────────────────────────


def test_print_option_preview_no_io():
    import cli.popups as popups

    opened, sub_calls = [], []

    def _open_spy(*a, **kw):
        opened.append(a)
        raise AssertionError("渲染路径禁止 open()")

    def _sub_spy(*a, **kw):
        sub_calls.append(a)
        raise AssertionError("渲染路径禁止 subprocess")

    with mock.patch("builtins.open", side_effect=_open_spy), \
         mock.patch("subprocess.run", side_effect=_sub_spy):
        lines = []

        class _FakeConsole:
            def print(self, msg, *a, **kw):
                lines.append(str(msg))

        popups._print_option_preview(_FakeConsole(),
                                     {"kind": "diff", "text": "+1\n-2"},
                                     "「1. 改」的预览:")

    assert not opened and not sub_calls
    joined = "\n".join(lines)
    assert "「1. 改」的预览:" in joined
    assert "[green]" in joined and "[red]" in joined  # diff 逐行着色


def test_render_preview_none_and_empty():
    from cli.popups import render_preview
    assert render_preview(None) == []
    assert render_preview("") == []
    assert render_preview({"kind": "", "text": "  "}) == []


def test_render_preview_truncates_long_lines():
    from cli.popups import render_preview, PREVIEW_MAX_LINES

    text = "\n".join(f"line{i}" for i in range(50))
    out = render_preview(text)
    assert len(out) == PREVIEW_MAX_LINES + 1   # 截断标记行
    assert out[-1].startswith("… (另有")


# ── ⑧⑨ 非 TTY 编号兜底: 预览确认回路 + allow_custom ──────────────────────────


def _fake_console(answers):
    """cli.colors._console 替身: print 记行, input 按 answers 序返, 耗尽 → EOFError。"""
    printed = []

    class _Console:
        def print(self, msg=None, *a, **kw):
            printed.append(str(msg))

        def input(self, prompt="", *a, **kw):
            printed.append(f"\x00PROMPT\x00{prompt}")
            if not answers:
                raise EOFError
            return answers.pop(0)

    return _Console(), printed


def _run_fallback(question, options, answers, **kw):
    """驱动 select_option 的非 TTY 编号兜底路径 (stdin 非 tty, 测试环境成立)。

    返回 (select_option 结果, 打印/输入行序列)。
    """
    import asyncio
    import cli.colors
    import cli.popups as popups

    console, printed = _fake_console(list(answers))
    with mock.patch.object(cli.colors, "_console", console):
        return asyncio.run(popups.select_option(question, options, **kw)), printed


def test_fallback_no_preview_old_behavior_unchanged():
    """老调用 (无 preview 选项) → PickedOption(label=原label), 无确认回路。

    2026-11-15 语义迁移: allow_custom 默认翻 True 后, 老调用自动带「其他」行
    → 编号兜底 total 2→3 (prompt 范围 1-3); 本用例钉的是「无 preview → 无确认
    回路」, 选 2 仍回原 label, 确认回路数量不变。"""
    ret, printed = _run_fallback("选", ["1. 甲", "2. 乙"], ["2"])
    assert str(ret) == "2. 乙"
    assert ret.is_accepted
    prompts = [ln for ln in printed if ln.startswith("\x00PROMPT\x00")]
    assert len(prompts) == 1                      # 只有编号 prompt, 无确认回路
    assert "1-3" in prompts[0]                    # 2026-11-15 默认翻转: 2 项 + 1「其他」行


def test_fallback_preview_confirm_yes():
    ret, printed = _run_fallback(
        "选",
        [{"label": "1. 改文件", "description": "",
          "preview": {"kind": "diff", "text": "-a\n+b"}},
         {"label": "2. 不改"}],
        ["1", "y"],
        show_preview=True)
    assert str(ret) == "1. 改文件"
    assert ret.is_accepted
    joined = "\n".join(printed)
    assert "[green]" in joined and "[red]" in joined    # 预览渲染走了 diff 着色
    assert "确认选择" in joined


def test_fallback_preview_confirm_no_returns_none():
    ret, _ = _run_fallback(
        "选",
        [{"label": "1. 改文件", "description": "",
          "preview": {"kind": "diff", "text": "+b"}},
         {"label": "2. 不改"}],
        ["1", "n"])
    assert ret is None


def test_fallback_show_preview_false_skips_confirm():
    ret, printed = _run_fallback(
        "选",
        [{"label": "1. 改文件", "description": "",
          "preview": {"kind": "diff", "text": "+b"}},
         {"label": "2. 不改"}],
        ["1"],
        show_preview=False)
    assert str(ret) == "1. 改文件"
    assert ret.is_accepted
    assert not any("确认选择" in ln for ln in printed)


def test_fallback_allow_custom_returns_input_text():
    ret, printed = _run_fallback(
        "选", ["1. 甲", "2. 乙"], ["3", "我自己的答案"], allow_custom=True)
    assert ret == "我自己的答案"
    joined = "\n".join(printed)
    assert "自定义输入" in joined
    assert "1-3" in joined                       # 自定义项计入编号范围


def test_fallback_allow_custom_empty_input_cancels():
    ret, _ = _run_fallback("选", ["1. 甲"], ["2", ""], allow_custom=True)
    assert ret is None


def test_fallback_old_call_ignores_new_kwargs():
    """老签名调用 (不传 show_preview/allow_custom) → PickedOption(label=原label)。"""
    ret, printed = _run_fallback("选", ["1. 甲", "2. 乙"], ["1"])
    assert str(ret) == "1. 甲"
    assert ret.is_accepted
