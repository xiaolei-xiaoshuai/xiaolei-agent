"""回归: `\\u0000JSON_EMPTY_REPLY` 哨兵漏进 answer_display / 落盘答复

## 现场 (run 1793803589, chess_render 节点)

节点 `metadata.answer_display` 开头是：

```
\\u0000JSON_EMPTY_REPLY

**交付物**：…
```

`_JSON_EMPTY_REPLY` 是「LLM 回了 JSON chunk、content 与 reasoning 都为空」时的
提取失败哨兵（`_extract_text_from_json` 返回它，让调用方区分「提取失败」和
「提取到了空串」）。`_clean_reply_text` 只做**全等**判定 → 哨兵一旦被**拼接**
（例如后续又补了一段交付物说明）就漏网，原样进入：
  · `answer_display` / `answer_card`（给人看的答复）；
  · `_persist_run_state` 落盘的会话 JSON 与 `runs/<sid>` 快照；
  · 编排 `$dag` 的下游 ctx（经 `agent()` 的 output）。

## 修法

单一清洗函数 `_strip_empty_reply_sentinel()`：把哨兵**子串**从文本里剔除
（清完为空就返回空串），在收尾落盘 / 答复成形之前对 `ctx.final_answer` 做一次，
并在返回字典的 `answer_display` 上再兜一层（防止卡片路径把哨兵拼回去）。
"""
import inspect

import pytest

import core.multi_agent_v2.agents.react_core as rc


def test_sentinel_only_becomes_empty():
    assert rc._strip_empty_reply_sentinel(rc._JSON_EMPTY_REPLY) == ""


def test_sentinel_prefix_removed_body_kept():
    raw = rc._JSON_EMPTY_REPLY + "\n\n**交付物**：`/Users/Admin/Desktop/x.js`"
    got = rc._strip_empty_reply_sentinel(raw)
    assert rc._JSON_EMPTY_REPLY not in got
    assert got == "**交付物**：`/Users/Admin/Desktop/x.js`"


def test_sentinel_in_middle_removed():
    raw = "前文\n" + rc._JSON_EMPTY_REPLY + "\n后文"
    got = rc._strip_empty_reply_sentinel(raw)
    assert rc._JSON_EMPTY_REPLY not in got
    assert "前文" in got and "后文" in got


def test_plain_text_unchanged():
    for s in ("正常答复", "", "  ", "JSON_EMPTY_REPLY 只是文字"):
        assert rc._strip_empty_reply_sentinel(s) == s


def test_non_string_passthrough():
    assert rc._strip_empty_reply_sentinel(None) is None
    assert rc._strip_empty_reply_sentinel(123) == 123


def test_wired_before_persist_and_in_answer_display():
    """接线: 清洗必须在 `_persist_run_state` 之前 + `answer_display` 出口再兜一次。"""
    src = inspect.getsource(rc)
    _call = src.index("_strip_empty_reply_sentinel(ctx.final_answer)")
    _persist = src.index("_persist_run_state(ctx, task_description)")
    assert _call < _persist, "必须先清洗再落盘（否则会话快照里还带哨兵）"
    assert '_strip_empty_reply_sentinel(_answer_display or ctx.final_answer)' in src or (
        "_strip_empty_reply_sentinel(_answer_display)" in src
    ), "answer_display 出口要兜一层"
