# tests/regress/test_regress_declared_answer_no_file_write.py
"""回归: "已声明完成 + 有实质答案正文 + 零交付物" 不许被判死 (2026-10-22).

## 现场 (mini e2e, 2026-10-21 12:57)

1 个子代理只看 gateway 一个目录，600s 预算，实际 310s 结束：

```
12:57:33  子代理 update_goal(action=complete)，理由"已读完全部 12 个 py 文件"
12:57:54  LLM 返回 3684 字完整报告（tool_calls=False）  ← 答案正文已经写好了
12:57:54  Stall guard: _real_round_gap>=5 → break,
          exit_reason = idle_round_limit（在 _FAILURE_EXIT_REASONS 里）
12:57:54  spawn: "子代理未返回有效结果"（output 空）
12:58:38  主代理自己 write_file 了一遍同样的内容
```

即：子代理把活干完了、结论也写出来了，只差一次 `write_file`，却被判失败，
主代理只能重做一次。根因是**两层语义不一致**：
`_postcondition_gate` 认为"声明完成 + 实质文本"可接受，而 stall guard 在轮内
先 break 并标了判死类 exit_reason。

## 修法

stall guard 命中时先问 `_declared_answer_stall_action(ctx)`：

- 第一次 → `("nudge", 正文)`：注入强制 write_file 指令（正文原样附在指令里，
  防压缩已裁掉上一条 assistant 消息），本轮 `continue`，不判死；
- 第二次仍未落盘 → `("accept", 正文)`：收下正文，`exit_reason=completed_with_answer`
  （`_result_success` 判 success=True，正文能回传主代理）；
- 不适用 → `("", "")`，走原 stall guard pause 逻辑（真·空转仍照旧守护）。
"""

from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _DECLARED_ANSWER_NUDGE_MAX_CHARS,
    _declared_answer_stall_action,
    _declared_answer_without_file,
    _declared_answer_write_nudge,
)

_LONG_ANSWER = (
    "## gateway 目录模块分析\n\n"
    "| 模块 | 职责 | 关键内容 |\n|---|---|---|\n"
    "| `config.py` | GatewayConfig 数据类 | bind / port / host |\n"
    "| `service.py` | GatewayService 生命周期 | start/stop、state 机 |\n"
    "| `app.py` | 组装 FastAPI | build_app() 注入 service |\n\n"
    + "路由层 5 个模块互相独立，均由 lifespan 注册；异常统一走 exceptions.py。\n" * 5
)


def _ctx(**kw):
    base = dict(
        _agent_declared_complete=True,
        final_answer="",
        tool_results=[],
        task_progress=None,
        _pending_reply=_LONG_ANSWER,
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ── 判定: 什么时候算"有正文没落盘" ──

def test_declared_with_answer_and_no_file_returns_text():
    txt = _declared_answer_without_file(_ctx())
    assert txt.startswith("## gateway 目录模块分析")
    assert len(txt) > 150


def test_not_declared_returns_empty():
    """没调 update_goal(complete) → 走原 stall guard（防"探查够了糊弄一段文字"）。"""
    assert _declared_answer_without_file(_ctx(_agent_declared_complete=False)) == ""


def test_already_has_final_answer_returns_empty():
    assert _declared_answer_without_file(_ctx(final_answer="已有答案")) == ""


def test_write_file_success_returns_empty():
    """真的写过文件 → 走正常交付物门，不在这里兜。"""
    ctx = _ctx(tool_results=[{
        "success": True,
        "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/a.md"}},
    }])
    assert _declared_answer_without_file(ctx) == ""


def test_failed_write_file_still_counts_as_no_deliverable():
    """write_file 失败（success=False）不算产出。"""
    ctx = _ctx(tool_results=[{
        "success": False,
        "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/a.md"}},
    }])
    assert _declared_answer_without_file(ctx)


def test_task_progress_file_written_returns_empty():
    cap = SimpleNamespace(kind="file_written", detail="/tmp/a.md")
    ctx = _ctx(task_progress=SimpleNamespace(completed_capabilities=[cap]))
    assert _declared_answer_without_file(ctx) == ""


def test_short_answer_returns_empty():
    """1 句话糊弄不算实质答案（_has_substantive_answer <150 字）。"""
    assert _declared_answer_without_file(_ctx(_pending_reply="已分析完 gateway 目录。")) == ""


def test_interim_statement_returns_empty():
    """'接下来我…' 是中间态声明，不是答案正文。"""
    assert _declared_answer_without_file(
        _ctx(_pending_reply="接下来我会把这份分析写进文件，然后再确认。")
    ) == ""


def test_raw_json_chunk_returns_empty():
    """P0-1: 原始 JSON chunk（content 空 + 悬空 tool_call）不许当答案。"""
    assert _declared_answer_without_file(
        _ctx(_pending_reply='{"choices": [{"message": {"content": ""}}]}')
    ) == ""


def test_no_pending_reply_returns_empty():
    assert _declared_answer_without_file(_ctx(_pending_reply="")) == ""


# ── 两段式动作 ──

def test_first_hit_nudges_second_hit_accepts():
    ctx = _ctx()
    action, txt = _declared_answer_stall_action(ctx)
    assert action == "nudge"
    assert len(txt) > 150
    # 第二次：强推过了还是没写 → 收下文本，不许再 nudge
    action2, txt2 = _declared_answer_stall_action(ctx)
    assert action2 == "accept"
    assert txt2 == txt


def test_nudge_is_bounded_once():
    """同一 ctx 无论调用多少次，只 nudge 一次（防每轮刷屏烧配额）。"""
    ctx = _ctx()
    assert _declared_answer_stall_action(ctx)[0] == "nudge"
    assert _declared_answer_stall_action(ctx)[0] == "accept"
    assert _declared_answer_stall_action(ctx)[0] == "accept"


def test_not_applicable_returns_empty_action():
    assert _declared_answer_stall_action(_ctx(_agent_declared_complete=False)) == ("", "")


def test_nudge_after_nudge_flag_ignores_no_answer():
    """强推过一次但此时没有答案正文 → 不适用，交回原 stall guard。"""
    ctx = _ctx(_pending_reply="", _declared_write_nudge_used=True)
    assert _declared_answer_stall_action(ctx) == ("", "")


# ── 指令文案 ──

def test_nudge_embeds_body_verbatim_and_demands_write_file():
    txt = _declared_answer_write_nudge(_LONG_ANSWER)
    assert "write_file" in txt
    assert "## gateway 目录模块分析" in txt, "正文必须原样附上（压缩可能已裁掉上一条消息）"
    assert "不要" in txt and "read_file" in txt


def test_nudge_truncates_huge_body():
    huge = "很长" * (_DECLARED_ANSWER_NUDGE_MAX_CHARS)
    txt = _declared_answer_write_nudge(huge)
    assert "已截断" in txt
    assert len(txt) < _DECLARED_ANSWER_NUDGE_MAX_CHARS + 2000
