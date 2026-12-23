"""2026-11-29 外层循环 pending 循环「继续」回复通道回归守卫（现场 0d47ab51，D 组）。

根因：内层以确认弹窗 / 「需要您的确认」交接收尾（B 组 waiting_for_user）后，
用户的后续回复（「继续」「继续修复」或同任务换词「使用ego浏览器来帮我打开魔塔
社区注册免费的api」）旧来被当新 smart_request → 开全新循环、各烧 3 轮各拉
task_stuck 闸。账本证据：现场同任务换词 3 次各开新 loop（9a4650e2/37161ebd/
c375c258），全部 task_stuck。

修法（D 组，cli/handlers/loop_handler.try_resume_pending_loop）：
  ① 「继续」类短语精确词表 + ≤12 字 继续/接着/继续吧/接着吧 收尾规则 →
     重驱最近的可重驱候选循环；
  ② 任务换词折叠：输入与 pending 循环任务文案 difflib 相似度 ≥ 阈值
     （XIAOLEI_LOOP_RESUME_SIM 默认 0.65；<=0 关）→ 重驱原循环不开新。
候选口径：pending（done==False，含 waiting_for_user）永远可重驱；已关闭
循环仅 exit_reason ∈ {task_stuck, max_iterations_reached, wall_cap_reached}
且 saved_at 在新鲜度窗口内（XIAOLEI_LOOP_RESUME_RECENT_S 默认 3600s；
<=0 只认 pending）。all_done / user_stopped 永不。
重驱 = /goal add 同口径：reset 终态 + _stuck 清零（不清零则 task_stuck
循环第一轮就被旧计数秒拉闸）+ 扩迭代预算 + persist + 挂 cli。
接入点：chat_handler handle_smart_request / _with_history 在
maybe_attach_continuation 之前，命中即 return，异常吞掉（非致命）。

红线：
  - 「继续上次」是 task_continuation goals 续接的独占标记，D 组词表不含它；
  - 含 不/别（「先不继续了」）是明确反信号，不吃；
  - 相似度折叠只对 pending 候选（closed 循环已拉闸过，换词再撞旧任务
    多半误伤新任务）。
"""
from __future__ import annotations

import asyncio
import inspect
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.memory import conversation_ledger as cl
from core.memory import loop_continuation as lc
import cli.handlers.loop_handler as lh

# 现场 0d47ab51 的真实字符串（换词折叠阈值就是拿这批校准的）
T1 = "使用ego浏览器来帮我打开魔塔社区注册免费的APIKey"
T2 = "使用ego浏览器来帮我打开魔塔社区注册免费的api"   # 现场换词①：ratio 0.83
T_UNRELATED = "帮我写一份季度周报"


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    """把账本根指到 tmp_path，绝不碰 ~/.xiaolei/。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def _save(loop_id, *, done=False, exit_reason="", saved_at=None,
          task_desc=T1, stuck=0, iteration=3):
    state = {
        "iteration": iteration,
        "tasks": [{"desc": task_desc, "done": False, "stuck": stuck}],
        "conditions": [],
        "exit_reason": exit_reason,
        "done": done,
        "max_iterations": 10,
        "_stuck": {"0": stuck},
    }
    if saved_at is not None:
        state["saved_at"] = saved_at.isoformat(timespec="seconds")
    lc.save_loop_state(loop_id, "u", "s", state)
    return state


def _cli():
    return SimpleNamespace(user_id="u", session_id="s", loop_manager=None)


def _backdate_ts(ledger_root, loop_id: str, when: datetime) -> None:
    """把账本里某 loop 全部条目的 ts 改写为 when（list_loops 的排序/新鲜度
    用的是账本条目 ts 即写入时刻，不是 meta saved_at —— 测试里模拟"旧循环"
    只能改 ts 本身）。"""
    user_dir = Path(ledger_root) / "u"
    for f in user_dir.glob("*.jsonl"):
        lines = f.read_text().splitlines()
        out, touched = [], False
        for line in lines:
            if not line.strip():
                continue
            e = json.loads(line)
            if (e.get("meta") or {}).get("loop_id") == loop_id:
                e["ts"] = when.isoformat(timespec="seconds")
                touched = True
            out.append(json.dumps(e, ensure_ascii=False))
        if touched:
            f.write_text("\n".join(out) + "\n")


def _patch_driver(monkeypatch, calls):
    """重驱收尾不打真 LLM：_run_loop_iterations 换成记录桩。
    calls 元素 = (lm, 驱动起点 done, 驱动起点 exit_reason, 驱动起点 _stuck)。"""
    async def fake_run(cli, lm, run_react_fn, *, single_iteration=False):
        calls.append((lm, lm.done, lm.exit_reason, dict(lm._stuck)))
        lm.done = True
        lm.exit_reason = "all_done"
    monkeypatch.setattr(lh, "_run_loop_iterations", fake_run)
    monkeypatch.setattr(lh, "_build_run_react_fn", lambda cli: lambda d: {})


class TestResumePhrase:
    def test_resume_phrases_matched(self):
        for p in ["继续", "继续吧", "接着干", "ok", "OK", "好的，继续吧",
                  "注册完了继续", "邮箱填完了继续", "继续吧。"]:
            assert lh._is_resume_phrase(p), p

    def test_goals_continuation_marker_excluded(self):
        # 「继续上次」是 task_continuation goals 续接的独占标记，D 组词表不含
        assert not lh._is_resume_phrase("继续上次")
        assert not lh._is_resume_phrase("继续上次任务")

    def test_new_task_phrases_not_consumed(self):
        assert not lh._is_resume_phrase("我自己来干")
        assert not lh._is_resume_phrase(T_UNRELATED)
        # 现场换词②整体不是短语（>12 字且不以 继续/接着 收尾）→ 走相似度通道
        assert not lh._is_resume_phrase(T2)

    def test_negation_not_consumed(self):
        assert not lh._is_resume_phrase("先不继续了")
        assert not lh._is_resume_phrase("别继续了")

    def test_norm_lowercases_and_strips_punct(self):
        assert lh._norm_resume_text("APIKey") == "apikey"
        assert lh._norm_resume_text("注册完了，继续") == "注册完了继续"
        assert lh._norm_resume_text("好的， 继续吧！") == "好的继续吧"
        assert lh._norm_resume_text("") == ""


class TestCandidateEligibility:
    def test_pending_waiting_loop_is_candidate(self, ledger_env):
        _save("L-WAIT", done=False, exit_reason="waiting_for_user", stuck=0)
        cands = lh._resume_candidates(_cli())
        assert [s.get("loop_id") for s in cands] == ["L-WAIT"]
        assert cands[0]["_resume_pending"] is True

    def test_closed_task_stuck_in_window_eligible(self, ledger_env):
        _save("L-STUCK", done=True, exit_reason="task_stuck", stuck=3)
        cands = lh._resume_candidates(_cli())
        assert [s.get("loop_id") for s in cands] == ["L-STUCK"]
        assert cands[0]["_resume_pending"] is False

    def test_all_done_never_eligible(self, ledger_env):
        _save("L-DONE", done=True, exit_reason="all_done")
        assert lh._resume_candidates(_cli()) == []

    def test_user_stopped_never_eligible(self, ledger_env):
        _save("L-STOP", done=True, exit_reason="user_stopped")
        assert lh._resume_candidates(_cli()) == []

    def test_stale_closed_loop_outside_window(self, ledger_env):
        # 默认窗口 3600s < 2h → 出窗（新鲜度看账本条目 ts）
        _save("L-OLD", done=True, exit_reason="task_stuck")
        _backdate_ts(ledger_env, "L-OLD", datetime.now() - timedelta(hours=2))
        assert lh._resume_candidates(_cli()) == []

    def test_recent_window_env_zero_means_pending_only(self, ledger_env, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_RESUME_RECENT_S", "0")
        _save("L-WAIT", done=False, exit_reason="waiting_for_user")
        _save("L-STUCK", done=True, exit_reason="task_stuck", stuck=3)
        cands = lh._resume_candidates(_cli())
        assert [s.get("loop_id") for s in cands] == ["L-WAIT"]

    def test_no_loops_no_candidates(self, ledger_env):
        assert lh._resume_candidates(_cli()) == []


class TestRephraseFolding:
    def test_incident_rephrase_folds_to_pending_loop(self, ledger_env, monkeypatch):
        _save("L-PEND", done=False, exit_reason="waiting_for_user")
        calls = []
        _patch_driver(monkeypatch, calls)
        cli = _cli()
        hit = asyncio.run(lh.try_resume_pending_loop(T2, cli))
        assert hit is True
        assert len(calls) == 1
        lm = calls[0][0]
        assert lm.loop_id == "L-PEND"
        assert cli.loop_manager is lm

    def test_unrelated_task_not_folded(self, ledger_env, monkeypatch):
        _save("L-PEND", done=False, exit_reason="waiting_for_user")
        calls = []
        _patch_driver(monkeypatch, calls)
        assert asyncio.run(lh.try_resume_pending_loop(T_UNRELATED, _cli())) is False
        assert calls == []

    def test_phrase_channel_still_works_when_sim_disabled(self, ledger_env, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_RESUME_SIM", "0")
        _save("L-PEND", done=False, exit_reason="waiting_for_user")
        calls = []
        _patch_driver(monkeypatch, calls)
        assert asyncio.run(lh.try_resume_pending_loop("继续", _cli())) is True
        assert asyncio.run(lh.try_resume_pending_loop(T2, _cli())) is False
        assert len(calls) == 1

    def test_phrase_hit_picks_newest_candidate(self, ledger_env, monkeypatch):
        _save("L-OLD", done=False, exit_reason="waiting_for_user", task_desc="旧任务")
        _save("L-NEW", done=False, exit_reason="waiting_for_user", task_desc="新任务")
        # 两条 ts 同秒时排序不稳定 → 把旧循环 ts 回拨 30 分钟保证 L-NEW 最新
        _backdate_ts(ledger_env, "L-OLD", datetime.now() - timedelta(minutes=30))
        calls = []
        _patch_driver(monkeypatch, calls)
        assert asyncio.run(lh.try_resume_pending_loop("继续", _cli())) is True
        assert calls[0][0].loop_id == "L-NEW"

    def test_closed_loop_task_not_folded_by_sim(self, ledger_env, monkeypatch):
        # closed 候选（task_stuck 拉闸过的）不参与相似度折叠 —— 防误伤新任务
        _save("L-STUCK", done=True, exit_reason="task_stuck", stuck=3)
        calls = []
        _patch_driver(monkeypatch, calls)
        assert asyncio.run(lh.try_resume_pending_loop(T2, _cli())) is False
        assert calls == []


class TestRedriveMechanics:
    def test_redrive_resets_terminal_markers_and_stuck(self, ledger_env, monkeypatch):
        _save("L-STUCK", done=True, exit_reason="task_stuck", stuck=3)
        calls = []
        _patch_driver(monkeypatch, calls)
        cli = _cli()
        assert asyncio.run(lh.try_resume_pending_loop("继续", cli)) is True
        lm, start_done, start_reason, start_stuck = calls[0]
        # 驱动起点（= 重驱收尾之后、跑轮之前）：终态全重置
        assert start_done is False
        assert start_reason is None
        # _stuck 必须清零 —— 否则 task_stuck 循环第一轮就被旧计数 3 秒拉闸
        assert start_stuck == {}
        # 扩迭代预算：>= iteration+10（3+10=13），且受 XIAOLEI_LOOP_BUDGET_CAP 封顶
        assert lm.max_iterations >= 13
        assert cli.loop_manager is lm
        # 新快照已落账（可被后续 /goal status、再续接读到）
        st = lc.load_loop_state("L-STUCK", "u")
        assert st["done"] is False
        # 重驱快照落账时 exit_reason 为空（reason 已在重驱时清空；驱动桩随后
        # 置的 all_done 没有再落账 —— 桩替代了真驱动）
        assert st["exit_reason"] in ("", None)

    def test_redrive_budget_capped_by_env(self, ledger_env, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_BUDGET_CAP", "20")
        _save("L-STUCK", done=True, exit_reason="task_stuck", stuck=3,
              iteration=30)
        calls = []
        _patch_driver(monkeypatch, calls)
        assert asyncio.run(lh.try_resume_pending_loop("继续", _cli())) is True
        assert calls[0][0].max_iterations == 20

    def test_no_candidates_returns_false(self, ledger_env, monkeypatch):
        calls = []
        _patch_driver(monkeypatch, calls)
        assert asyncio.run(lh.try_resume_pending_loop("继续", _cli())) is False
        assert calls == []

    def test_sim_threshold_env_readable(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_RESUME_SIM", "0.9")
        assert lh._resume_sim_threshold() == 0.9
        monkeypatch.setenv("XIAOLEI_LOOP_RESUME_SIM", "garbage")
        assert lh._resume_sim_threshold() == 0.65


class TestDriverHookSource:
    """接入点守卫：chat_handler 两条 smart 通道都必须在 maybe_attach_
    continuation 之前试 D 组通道，且异常吞掉（非致命）。"""

    def _src(self, method_name):
        from cli.handlers.chat_handler import ChatHandler
        return inspect.getsource(getattr(ChatHandler, method_name))

    def test_smart_request_hook_before_continuation(self):
        src = self._src("handle_smart_request")
        idx_d = src.index("try_resume_pending_loop(request")
        idx_c = src.index("maybe_attach_continuation(")
        assert idx_d < idx_c
        assert "外层循环继续回复通道异常" in src

    def test_with_history_hook_before_continuation(self):
        src = self._src("handle_smart_request_with_history")
        idx_d = src.index("try_resume_pending_loop(request")
        idx_c = src.index("maybe_attach_continuation(")
        assert idx_d < idx_c
        assert "外层循环继续回复通道异常" in src
