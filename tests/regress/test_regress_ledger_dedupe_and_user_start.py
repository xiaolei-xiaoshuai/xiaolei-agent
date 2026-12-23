# tests/regress/test_regress_ledger_dedupe_and_user_start.py
"""回归守卫: 账本进程内去重 + user 条目在任务开头落（不再在收口处连写）。

根因 (2026-11-18, 10:32 用户现场): 同一段 final_answer 由 3 处出口
连写（轮末文本写、quality-gate PASS 收尾、closeout 直写 append_entry），
10:32 会话账本里同一条 assistant 内容落了 3 行；且 user 条目落在了
收口处（10:35:08）而非任务开头（10:32:00），账本时序倒挂，翻账本
看着像"最后才提问"。

修复：
  - append_entry 对 user/assistant 做 (sid, role, 内容) 的 sha1 回溯
    兜底去重（_DEDUPE_WINDOW_S，process-local，tool/llm_round 不去重）；
  - react_core M8 缝在任务开头落 user 条目并置 ctx._user_entry_ledgered；
    closeout 只在 flag 缺失时兜底，最终回答走 _ledger_log_final_answer
   （内容变化才落）。

守卫目标（hermetic: tmp 账本 root，无 LLM / 无网络，不碰 ~/.xiaolei）：
  A. 进程内去重（append_entry 的 _dedupe_check）：
     1) assistant 同 sid 同内容连写 → 1 行；
     2) assistant 不同内容 → 各 1 行，不互相吞；
     3) user 同内容连写 → 1 行；
     4) tool 同内容连写 → 2 行（tool 不去重）；
     5) 窗口过期（_DEDUPE_WINDOW_S 设为 -1 秒）→ 同内容可再次写；
  B. react_core 源码结构（防回退到旧直写）：
     6) 任务开头处写 user 条目并置 ctx._user_entry_ledgered；
     7) closeout 只兜底（if not getattr(ctx, '_user_entry_ledgered', False)）；
     8) 收口最终回答走 _ledger_log_final_answer（去重入口）；
     9) user 条目记 _raw_user_input（原始输入，不被 goal 续跑改写）。
旧实现必红：无去重；user 条目只在收口处直写 append_entry。
"""
import re

import pytest

import core.memory.conversation_ledger as cl
import core.multi_agent_v2.agents.react_core as rc_mod


@pytest.fixture(autouse=True)
def _ledger_env(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
    # 进程内去重窗口跨用例串味：每用例重置
    cl._recent_writes.clear()
    yield
    cl._recent_writes.clear()


def _role_counts(uid="u1"):
    from collections import Counter
    return Counter(e.get("role") for e in cl._iter_entries(uid))


# ── A. 进程内去重 ──


def test_assistant_same_content_deduped_to_one_line():
    sid = "dedupe-assist-001"
    for _ in range(3):
        cl.append_entry("u1", sid, "assistant",
                        "最终回答：GitHub 查找完毕，共 12 个仓库。",
                        task="查 GitHub", full=True)
    assert _role_counts()["assistant"] == 1, "同内容连写应被回溯去重"


def test_assistant_different_content_not_deduped():
    sid = "dedupe-assist-002"
    cl.append_entry("u1", sid, "assistant", "第一版结论", task="t", full=True)
    cl.append_entry("u1", sid, "assistant", "第二版结论（内容变了）", task="t", full=True)
    assert _role_counts()["assistant"] == 2


def test_user_same_content_deduped():
    sid = "dedupe-user-001"
    cl.append_entry("u1", sid, "user", "查 GitHub 上的这个项目", task="t", full=True)
    cl.append_entry("u1", sid, "user", "查 GitHub 上的这个项目", task="t", full=True)
    assert _role_counts()["user"] == 1


def test_tool_not_deduped():
    sid = "dedupe-tool-001"
    cl.append_entry("u1", sid, "tool", "[fetch_url] result", tool="fetch_url",
                    tool_success=True, tool_args="...", full=True)
    cl.append_entry("u1", sid, "tool", "[fetch_url] result", tool="fetch_url",
                    tool_success=True, tool_args="...", full=True)
    assert _role_counts()["tool"] == 2


def test_dedupe_window_expiry_allows_rewrite(monkeypatch):
    sid = "dedupe-window-001"
    monkeypatch.setattr(cl, "_DEDUPE_WINDOW_S", -1.0)
    cl.append_entry("u1", sid, "assistant", "结论 A", task="t", full=True)
    cl.append_entry("u1", sid, "assistant", "结论 A", task="t", full=True)
    assert _role_counts()["assistant"] == 2, "窗口已过期则不再去重"


# ── B. react_core 源码结构：user 条目在任务开头 + 收口兜底 + 去重入口 ──


def _rc_source() -> str:
    import core.multi_agent_v2.agents.react_core as m
    import inspect
    return inspect.getsource(m)


def test_react_core_writes_user_at_task_start():
    src = _rc_source()
    assert "_user_entry_ledgered = True" in src, "任务开头必须置 user_entry_ledgered 标志"
    assert "账本 user 条目开头发" in src, "开头处应有账本 user 条目注释/落点"
    assert "_lg_task_entry" in src or "task=_lg_task_entry[:200]" in src
    # user 条目记原始输入（_raw_user_input），不被 goal 续跑改写
    assert "_raw_user_input" in src
    assert "goal 续跑会改写 task_description" in src


def test_react_core_closeout_is_flag_guarded_fallback():
    src = _rc_source()
    # 2026-11-30 迁移: 旧断言钉死单引号字面量, 11-20 工作线把该行重排成双引号
    # (语义未变: 仍是 flag 缺失才兜底) → 改引号不敏感匹配, 测试未删
    assert re.search(
        r"if not getattr\(ctx, ['\"]_user_entry_ledgered['\"], False\):", src
    ), "closeout 只在 flag 缺失时兜底补发"
    assert "最终回答改走 _ledger_log_final_answer" in src or "_ledger_log_final_answer()" in src


def test_react_core_final_answer_through_dedup_aware_path():
    src = _rc_source()
    assert "_ledger_log_final_answer()" in src, "最终回答必须走去重入口"


def test_react_core_no_direct_closeout_assistant_append():
    src = _rc_source()
    # 旧回归：closeout 不再直写 assistant append_entry（绕过去重）
    assert '_lg_append(_uid_lg, _sid, "assistant"' not in src, \
        "closeout 不得直写 assistant 条目"
