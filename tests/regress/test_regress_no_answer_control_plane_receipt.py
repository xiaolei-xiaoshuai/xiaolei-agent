# tests/regress/test_regress_no_answer_control_plane_receipt.py
"""回归: 收尾不得把控制面工具回执当答复 + 兜底答案必须落库 (2026-10-27 真机 cli.py)。

## 现场 (session df20ffb3, 真跑 `python cli.py "读取 cli.py 前 30 行…"`)

模型读了文件后连调两次 `update_goal(complete)`，正文一个字没写。收尾时：

1. LLM 总结兜底没产出（超时/空回复）；
2. "取最后一条成功工具结果"兜底命中的正是 `update_goal` 的系统回执
   `✅ 完成声明已记录。系统将校验交付物证据…`；
3. 这句回执被当成答案打印，CLI 还配了"· 已给出回答（模型没有更多动作…）"；
4. 该答案**从未落库** —— DB 里 `messages` 只有 1 条 user + 6 条 tool，
   **零 assistant 行**，`-c` 续接 / 历史回看 / UI 全看不到这轮说了什么。

用户视角：任务"执行完了就完了"，没有回复。

## 修法（本文件钉住的行为）

1. `_CONTROL_PLANE_TOOLS`（update_goal / write_todos）的结果**不进**答复素材：
   既不喂给收尾总结器，也不当"最后一条成功工具结果"。
2. 收尾兜底第三层 `_mechanical_answer_from_tool_results`：LLM 总结失败且无可用
   单条结果时，用工具流水机械交代（读了/写了哪些文件、成功失败数、最后输出片段），
   并明确标注"机械记录，不是模型结论"。
3. 收尾前补落一次 `_ledger_log_final_answer()`：循环外兜底填上的 final_answer
   也要进单一真相源（否则 SoT 里永远没有 assistant 行）。
   C10 迁移注记 (2026-11-18)：agent 流水 SQLite 写全停（C9 停 messages / C10 停
   sessions）—— 落库口径 = JSONL 账本 append_entry(role=assistant), 用例 4 已迁移。

守卫目标（hermetic: 假 chain 预置 tool_results，无 LLM / 无网络）：
  1) 只有 update_goal 回执 → 答复**不得**是该回执
  2) read_file + update_goal → 机械交代含文件路径、不含回执文案
  3) 无实质工具流水 → 机械交代返回空串（不脑补）
  4) 兜底答案落库：assistant 行被写入（safe_record_message 收到 role=assistant）
"""
import asyncio

import pytest

import core.multi_agent_v2.agents.react_core as rc


# ── 假中间件链: 直接把 ctx 置成"收尾态 + 预置工具流水" ─────────────────

class _FakeChain:
    def __init__(self, seed):
        self._seed = seed

    async def on_start(self, ctx):
        self._seed(ctx)
        ctx.interrupted = True
        ctx.exit_reason = "idle_round_limit"

    async def on_llm_invoke(self, ctx, **kw):
        return []

    async def on_tool_end(self, ctx):
        return None

    async def on_finish(self, ctx):
        pass

    def bind_agent(self, agent):
        pass


def _tool(name, args, text, success=True):
    return {
        "tool_call": {"name": name, "arguments": args},
        "success": success,
        "result": {"content": [{"text": text}]},
    }


_UPDATE_GOAL_RECEIPT = _tool(
    "update_goal",
    {"status": "complete", "summary": "读完了"},
    "✅ 完成声明已记录。系统将校验交付物证据；若交付物未写入磁盘将被驳回。",
)
_READ_RESULT = _tool(
    "read_file",
    {"path": "/tmp/demo/cli.py"},
    "📄 cli.py | 行 1-30/318\n#!/usr/bin/env python3\n\"\"\"小雷版 CLI 入口\"\"\"",
)


class _Ctx:
    """_mechanical_answer_from_tool_results 的最小 ctx 替身。"""

    def __init__(self, tool_results, task_description="测试任务"):
        self.tool_results = tool_results
        self.task_description = task_description


# ── 纯函数: 机械交代 ────────────────────────────────────────────────

def test_mechanical_answer_empty_when_only_control_plane():
    """只有 update_goal 回执 → 无实质素材 → 返回空串 (不脑补)。"""
    out = rc._mechanical_answer_from_tool_results(_Ctx([_UPDATE_GOAL_RECEIPT]), "任务")
    assert out == "", f"控制面回执不该被当素材: {out!r}"


def test_mechanical_answer_skips_receipt_keeps_files():
    """read_file + update_goal → 含文件路径, 不含"完成声明已记录"。"""
    out = rc._mechanical_answer_from_tool_results(
        _Ctx([_READ_RESULT, _UPDATE_GOAL_RECEIPT]), "读取 cli.py")
    assert out, "有实质工具流水时应产出机械交代"
    assert "/tmp/demo/cli.py" in out
    assert "完成声明已记录" not in out, f"回执文案漏进正文: {out!r}"
    assert "机械" in out and "不是模型的分析结论" in out


def test_mechanical_answer_empty_without_tools():
    """零工具流水 → 空串。"""
    assert rc._mechanical_answer_from_tool_results(_Ctx([]), "任务") == ""


# ── 端到端: 收尾兜底不得把回执当答案 ─────────────────────────────────

def _run_react_with(seed, monkeypatch, record=None):
    monkeypatch.setattr(rc, "build_default_chain", lambda: _FakeChain(seed))
    # 收尾总结器的 LLM 一律不可用 → 强制走工具结果 / 机械交代兜底
    import core.engine.llm_backend as lb

    class _DeadRouter:
        backend = None

        async def chat(self, *a, **k):
            raise RuntimeError("LLM 不可用（测试替身）")

        def get_model(self):
            return "stub"

    monkeypatch.setattr(lb, "get_llm_router", lambda: _DeadRouter())

    # 账本/DB 写入替身 — 不触真实家目录
    import core.memory.conversation_ledger as ledger
    import core.memory.session_db_standard as sds

    calls = []
    monkeypatch.setattr(ledger, "append_entry", lambda *a, **k: calls.append(("ledger",) + a))
    monkeypatch.setattr(
        sds, "safe_record_message",
        lambda sid, role, content, *a, **k: calls.append(("db", sid, role, content)) or True,
    )
    out = asyncio.run(rc.run_react_guarded(
        task_description="读取 cli.py 前 30 行并一句话说明",
        max_rounds=1,
        is_subagent=True,
    ))
    return out, calls


def test_tail_does_not_use_update_goal_receipt_as_answer(monkeypatch):
    """真跑 run_react 收尾: 只有 update_goal 回执 → answer 不得是该回执。"""
    def seed(ctx):
        ctx.tool_results = [_UPDATE_GOAL_RECEIPT]

    out, _ = _run_react_with(seed, monkeypatch)
    ans = str(out.get("answer") or "")
    assert "完成声明已记录" not in ans, f"回执被当答案: {ans!r}"
    # 没有实质素材 → 不脑补, 保持空 (CLI 侧会打"没拿到回答"的可操作提示)
    assert ans == ""


def test_tail_uses_last_tool_result_not_receipt(monkeypatch):
    """read_file + update_goal → 用 read_file 的结果兜底, 不用回执。"""
    def seed(ctx):
        ctx.tool_results = [_READ_RESULT, _UPDATE_GOAL_RECEIPT]

    out, _ = _run_react_with(seed, monkeypatch)
    ans = str(out.get("answer") or "")
    assert ans, "有实质工具结果时不能啥也不给"
    assert "完成声明已记录" not in ans
    assert "cli.py" in ans


def test_tail_mechanical_answer_when_summary_dead(monkeypatch):
    """LLM 总结不可用 + 无可用单条结果 (只有"无输出"步骤) → 机械交代。"""
    _write_no_out = _tool(
        "write_file", {"path": "/tmp/demo/report.md", "content": "x"}, "(无输出)")

    def seed(ctx):
        ctx.tool_results = [_write_no_out, _UPDATE_GOAL_RECEIPT]

    out, _ = _run_react_with(seed, monkeypatch)
    ans = str(out.get("answer") or "")
    assert ans, "有实质流水时必须有交代 (用户不能啥也看不到)"
    assert "/tmp/demo/report.md" in ans
    assert "完成声明已记录" not in ans
    assert "机械" in ans
    assert out.get("success") is False, "机械交代不等于任务成功"


def test_tail_answer_is_persisted_to_ledger(monkeypatch):
    """循环外兜底填的答案必须落进单一真相源（JSONL 账本 assistant 条目）。

    C10 迁移（原 test_tail_answer_is_persisted）：原断言是 SQLite 行
    （safe_record_message 收到 role=assistant）—— C9/C10 起 agent 流水 SQLite
    写全停, 落库口径改 JSONL 账本（append_entry 收到 role=assistant）。
    否则账本里零 assistant 行, -c 续接 / 历史回看看不到这轮说了什么（原 incident）。"""
    def seed(ctx):
        ctx.tool_results = [_READ_RESULT]

    out, calls = _run_react_with(seed, monkeypatch)
    ans = str(out.get("answer") or "")
    assert ans, "本用例需要非空答案"
    # ledger 调用元组 = ("ledger", user_id, session_id, role, content)
    ledger_rows = [c for c in calls if c[0] == "ledger" and c[3] == "assistant"]
    assert ledger_rows, f"final_answer 未落账本, 调用记录: {calls}"
    assert ans[:50] in str(ledger_rows[-1][4]), "落账内容应与 final_answer 一致"
