"""回归守卫: 群「命题→并行 worker→verifier→synthesizer」阶段化编排（BOT 大圈 T6, 分期 1）。

来源: 2026-11-01「T6 群 swarm 编排（Hermes kanban_swarm 对齐，分期 1）」任务。
独立模块 `core/group/swarm.py`（不接线主投递流，与 T3 decider 同款模式）：

守卫语义（对照 Hermes kanban_swarm 拓扑 + 黑板协议）：
  1. 黑板：`blackboard_post` 同键后写覆盖 + `_authors` 留痕（后写者赢）；
  2. verifier **blocked** → 不启动 synthesizer，missing work 写回群流（mode=swarm_blocked）；
  3. verifier **pass** → synthesizer 结论段写回群流，from_sid = store.GROUP_SYNTHESIZER 哨兵；
  4. 崩溃恢复 `swarm_resume`：黑板有已完成事实（worker_<i>/verifier 已落）时跳过已完成节点，
     不从头重做（对照 task_continuation「只补抓缺的」口径）；
  5. 旧群定义无 topic → run_swarm 拒绝（SwarmNoTopicError，400 语义）；
  6. env 开关 XIAOLEI_GROUP_SWARM 默认关 → 入口不可达（SwarmEnvDisabledError）；
  7. run_swarm 拓扑：planning root 即时完成并把 {kind, goal, worker_count} 写黑板
     （机器可读事实，崩溃恢复按它认拓扑）。

红线（不许回退）:
  - worker/verifier/synthesizer 全走 spawn_subagent 公共 API 的 runner 注入点，
    不改 react_core.py / spawn.py 内部；
  - blocked 时 synthesizer 一次都不许启动；
  - 正文交付不落盘（synthesizer 结论经群消息流写回，from_sid=哨兵）。

风格: fake runner 注入（run_swarm(runner=...)），_hermetic_environment 自动 hermetic
（黑板落 XIAOLEI_STATE_DIR 临时目录，同 T3/T1 store 落盘口径）。
"""
import json
import os

import pytest

from core.group import swarm as group_swarm
from core.group import store as group_store


# ═══════════════════════════════════════════════════════════════════
# 夹具：带 topic 的群 + fake runner（记录每次子代理调用，返回设定结果）
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _enable_swarm_env(monkeypatch):
    """多数用例要开 env 开关；env 关闭的用例单独 monkeypatch.delenv。"""
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    yield


@pytest.fixture
def gid():
    row = group_store.create_group(
        "swarm 群", ["s-alpha", "s-beta"], lead_sid="s-alpha", topic="排查登录 500",
    )
    return row["gid"]


@pytest.fixture
def gid_no_topic():
    row = group_store.create_group("旧群", ["s-a"], lead_sid="s-a")
    return row["gid"]


class _Runner:
    """fake runner：按 task 文本特征返回预设结果，记录调用序列。"""

    def __init__(self, worker_outputs=(), verifier_gate="pass", verifier_missing=None,
                 synth_output="综合结论段"):
        self.worker_outputs = list(worker_outputs)
        self.verifier_gate = verifier_gate
        self.verifier_missing = verifier_missing
        self.synth_output = synth_output
        self.calls: list = []

    def __call__(self, task_text, profile, parent_sid, *, timeout_s, fork_turns="none"):
        self.calls.append(task_text)
        if "群 swarm 分工任务" in task_text:
            n = len([c for c in self.calls if "群 swarm 分工任务" in c]) - 1
            out = self.worker_outputs[n] if n < len(self.worker_outputs) else f"worker{n} 产出"
            return {"success": True, "output": out, "session_id": f"w{n}"}
        if "群 swarm 验证" in task_text:
            body = self.synth_verifier_body()
            return {"success": True, "output": body, "session_id": "v"}
        if "群 swarm 综合" in task_text:
            return {"success": True, "output": self.synth_output, "session_id": "s"}
        return {"success": False, "output": "", "error": "未识别任务"}

    def synth_verifier_body(self):
        missing_lines = "\n".join(f"- missing {m}" for m in (self.verifier_missing or []))
        if self.verifier_gate == "pass":
            return "核对完毕，证据足够\ngate: pass"
        return f"核对发现缺口\n{missing_lines}\ngate: blocked"


def _bot_rows(gid_):
    return [r for r in group_store.read_messages(gid_) if r["role"] == "bot"]


# ═══════════════════════════════════════════════════════════════════
# (1) 黑板：同键覆盖 + _authors 留痕
# ═══════════════════════════════════════════════════════════════════

class TestBlackboard:
    def test_post_same_key_last_write_wins_and_authors_tracked(self, gid):
        group_swarm.blackboard_post(gid, "plan", "v1", author="a")
        group_swarm.blackboard_post(gid, "plan", "v2", author="b")
        group_swarm.blackboard_post(gid, "other", "x", author="a")
        bb = group_swarm.blackboard_latest(gid)
        assert bb["plan"] == "v2", "同键后写覆盖"
        assert bb["_authors"]["plan"] == "b", "留痕必须记每个键的胜出写入者"
        assert bb["_authors"]["other"] == "a"
        assert "plan" not in bb["_authors"] or bb["_authors"]["plan"] == "b"

    def test_blackboard_file_is_jsonl_in_group_dir(self, gid, _hermetic_environment):
        p = group_store._blackboard_file(gid)
        group_swarm.blackboard_post(gid, "k", {"v": 1}, author="a")
        assert p.exists(), "黑板必须落 state_dir 下群目录（同 T3/T1 store 口径）"
        assert p.parent.name == gid, "黑板落群目录（同消息流口径：ui_group_messages/{gid}/blackboard.jsonl）"
        rows = [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
        assert len(rows) == 1
        assert rows[0]["key"] == "k" and rows[0]["value"] == {"v": 1}
        assert rows[0]["author"] == "a"
        assert "ts" in rows[0]

    def test_blackboard_latest_empty_group_returns_empty(self, gid):
        assert group_swarm.blackboard_latest(gid) == {}

    def test_bad_json_line_skipped(self, gid):
        p = group_store._blackboard_file(gid)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as fh:
            fh.write("{broken json\n")
            fh.write(json.dumps({"ts": 0, "author": "a", "key": "k", "value": "ok"}) + "\n")
        assert group_swarm.blackboard_latest(gid)["k"] == "ok", "坏行跳过、好行照收（store.read_messages 同口径）"

    def test_post_requires_key_and_author(self, gid):
        with pytest.raises(ValueError):
            group_swarm.blackboard_post(gid, "", "v", author="a")
        with pytest.raises(ValueError):
            group_swarm.blackboard_post(gid, "k", "v", author="")

    def test_post_missing_group_raises_keyerror(self):
        with pytest.raises(KeyError):
            group_swarm.blackboard_post("g-missing", "k", "v", author="a")


# ═══════════════════════════════════════════════════════════════════
# (2) verifier blocked → 不启动 synthesizer + missing work 写回群流
# ═══════════════════════════════════════════════════════════════════

class TestVerifierBlocked:
    def test_blocked_does_not_start_synth_and_writes_missing_to_group_stream(self, gid):
        runner = _Runner(
            worker_outputs=["w0 产出", "w1 产出"],
            verifier_gate="blocked",
            verifier_missing=["缺 w1 的证据", "goal 里第二个诉求没做"],
        )
        res = group_swarm.run_swarm(
            gid, "排查登录 500", ["s-alpha::w0", "s-beta::w1"], "s-ver",
            runner=runner, idempotency_key="k1",
        )
        assert res["gate"] == "blocked"
        assert res["blocked"] is True
        assert res["ok"] is False
        # 关键红线: synthesizer 一次都不许启动
        synth_calls = [c for c in runner.calls if "群 swarm 综合" in c]
        assert synth_calls == [], "blocked 时 synthesizer 不许启动"
        # missing work 写回群流（说话人 = verifier sid，mode=swarm_blocked）
        rows = _bot_rows(gid)
        blocked_rows = [r for r in rows if r.get("mode") == "swarm_blocked"]
        assert len(blocked_rows) == 1
        text = blocked_rows[0]["text"]
        assert "缺 w1 的证据" in text
        assert "goal 里第二个诉求没做" in text
        assert blocked_rows[0]["from_sid"] == "s-ver"

    def test_blocked_missing_written_to_blackboard_verifier_fact(self, gid):
        runner = _Runner(worker_outputs=["a", "b"], verifier_gate="blocked",
                         verifier_missing=["缺 A"])
        res = group_swarm.run_swarm(gid, "t", ["w0", "w1"], "v", runner=runner,
                                    idempotency_key="k2")
        bb = group_swarm.blackboard_latest(gid)
        assert bb["verifier"]["gate"] == "blocked"
        assert any("缺 A" in str(m) for m in bb["verifier"]["missing"])
        assert res["facts"].get("verifier", {}).get("gate") == "blocked"


# ═══════════════════════════════════════════════════════════════════
# (3) pass → synthesizer 结论段写回（from_sid=哨兵）
# ═══════════════════════════════════════════════════════════════════

class TestVerifierPass:
    def test_pass_runs_synth_and_writes_conclusion_with_sentinel_from_sid(self, gid):
        runner = _Runner(worker_outputs=["w0", "w1"], verifier_gate="pass",
                         synth_output="结论：登录 500 根因是 X")
        res = group_swarm.run_swarm(gid, "t", ["w0", "w1"], "v", runner=runner,
                                    idempotency_key="k3")
        assert res["ok"] is True
        assert res["gate"] == "pass"
        rows = _bot_rows(gid)
        synth_rows = [r for r in rows if r.get("mode") == "swarm_synth"]
        assert len(synth_rows) == 1
        assert synth_rows[0]["from_sid"] == group_store.GROUP_SYNTHESIZER, \
            "synthesizer 写回群流必须用 store.GROUP_SYNTHESIZER 哨兵 from_sid"
        assert "结论：登录 500 根因是 X" in synth_rows[0]["text"]
        # synthesizer 必须真启动过（与 blocked 对照）
        synth_calls = [c for c in runner.calls if "群 swarm 综合" in c]
        assert len(synth_calls) == 1

    def test_synth_task_carries_worker_outputs_and_blackboard(self, gid):
        runner = _Runner(worker_outputs=["alpha 结论", "beta 结论"],
                         verifier_gate="pass", synth_output="final")
        group_swarm.run_swarm(gid, "排查登录 500", ["w0", "w1"], "v", runner=runner)
        synth_task = [c for c in runner.calls if "群 swarm 综合" in c][0]
        assert "alpha 结论" in synth_task and "beta 结论" in synth_task
        assert "排查登录 500" in synth_task
        assert "正文交付不落盘" in synth_task or "不落盘" in synth_task

    def test_verifier_fail_marks_blocked_not_pass(self, gid):
        """verifier 子代理本身失败（success=False）→ gate=blocked，不许误放。"""
        calls = []

        def _runner(task_text, profile, parent_sid, *, timeout_s, fork_turns="none"):
            calls.append(task_text)
            if "群 swarm 分工任务" in task_text:
                return {"success": True, "output": "ok", "session_id": "w"}
            if "群 swarm 验证" in task_text:
                return {"success": False, "output": "", "error": "verifier 挂了"}
            return {"success": True, "output": "不该到这", "session_id": "s"}

        res = group_swarm.run_swarm(gid, "t", ["w0"], "v", runner=_runner)
        assert res["gate"] == "blocked"
        assert res["ok"] is False
        assert not any("群 swarm 综合" in c for c in calls)


# ═══════════════════════════════════════════════════════════════════
# (4) 崩溃恢复：swarm_resume 跳过已完成节点
# ═══════════════════════════════════════════════════════════════════

class TestResume:
    def _prime(self, gid, worker_done_count, verifier_state=None, synth_done=False,
               key="k-res"):
        """手工把黑板打到一个"崩到一半"的中间态。"""
        group_swarm.blackboard_post(gid, "topology", {
            "kind": group_swarm.SWARM_KIND,
            "goal": "t", "worker_count": 2,
            "worker_sids": ["w0", "w1"], "verifier_sid": "v",
            "synthesizer_sid": "synth", "idempotency_key": key,
        }, author="planning-root")
        for i in range(worker_done_count):
            group_swarm.blackboard_post(gid, f"worker_{i}",
                                       {"status": "done", "session_id": f"w{i}",
                                        "output_cap": f"worker{i} 产出", "ts": 0},
                                       author=f"w{i}")
        if verifier_state:
            group_swarm.blackboard_post(gid, "verifier", verifier_state, author="v")
        if synth_done:
            group_swarm.blackboard_post(gid, "synthesizer",
                                       {"status": "done", "session_id": "s", "ts": 0},
                                       author="synth")

    def test_resume_skips_done_nodes_does_not_redo(self, gid):
        """worker 全 done + verifier pass + synth done → resume 一次子代理都不跑。"""
        self._prime(gid, 2, verifier_state={"gate": "pass", "missing": [],
                                            "session_id": "v", "ts": 0},
                    synth_done=True)
        runner = _Runner()
        res = group_swarm.swarm_resume(gid, "k-res", runner=runner)
        assert res["ok"] is True
        assert runner.calls == [], "全部已完成 → 不重跑任何子代理"
        assert res["gate"] == "pass"

    def test_resume_skips_done_worker_runs_missing_verifier_and_synth(self, gid):
        """worker 全 done、verifier 未落 → 只补跑 verifier（pass）+ synthesizer。"""
        self._prime(gid, 2, verifier_state=None)
        runner = _Runner(worker_outputs=["w0", "w1"], verifier_gate="pass",
                         synth_output="续跑结论")
        res = group_swarm.swarm_resume(gid, "k-res", runner=runner)
        assert res["ok"] is True
        kinds = [c.splitlines()[0] for c in runner.calls]
        assert not any("分工任务" in k for k in kinds), "已 done 的 worker 不许重跑"
        assert any("验证" in k for k in kinds)
        assert any("综合" in k for k in kinds)
        rows = [r for r in _bot_rows(gid) if r.get("mode") == "swarm_synth"]
        assert rows and "续跑结论" in rows[-1]["text"]
        assert rows[-1]["from_sid"] == group_store.GROUP_SYNTHESIZER

    def test_resume_blocked_verifier_terminates_without_synth(self, gid):
        self._prime(gid, 2, verifier_state={"gate": "blocked",
                                            "missing": ["缺 w1 证据"],
                                            "session_id": "v", "ts": 0})
        runner = _Runner(synth_output="不该出现")
        res = group_swarm.swarm_resume(gid, "k-res", runner=runner)
        assert res["gate"] == "blocked" and res["ok"] is False
        assert not any("综合" in c for c in runner.calls), "blocked 恢复也不许启动 synthesizer"
        rows = [r for r in _bot_rows(gid) if r.get("mode") == "swarm_blocked"]
        assert rows and "缺 w1 证据" in rows[-1]["text"]

    def test_resume_wrong_idempotency_key_refused(self, gid):
        self._prime(gid, 0, key="k-a")
        res = group_swarm.swarm_resume(gid, "k-b", runner=_Runner())
        assert res.get("unrecoverable") is True, "key 不匹配拒绝恢复（防串场）"
        assert "不匹配" in res["reason"] or "idempotency_key" in res["reason"]

    def test_resume_without_topology_unrecoverable(self, gid):
        res = group_swarm.swarm_resume(gid, "k-none", runner=_Runner())
        assert res.get("unrecoverable") is True


# ═══════════════════════════════════════════════════════════════════
# (5) 无 topic → 拒绝（400 语义）
# ═══════════════════════════════════════════════════════════════════

class TestNoTopicGate:
    def test_run_swarm_refuses_group_without_topic(self, gid_no_topic):
        with pytest.raises(group_swarm.SwarmNoTopicError):
            group_swarm.run_swarm(gid_no_topic, "随便", ["w0"], "v",
                                  runner=_Runner(), idempotency_key="k")

    def test_create_group_topic_optional_and_absent_by_default(self):
        row = group_store.create_group("无主题群", ["s1"], lead_sid="s1")
        assert row.get("topic") is None, "旧群定义零影响：topic 缺省不落键"
        row2 = group_store.create_group("带主题群", ["s1"], topic="排查 X")
        assert row2.get("topic") == "排查 X"

    def test_explicit_topic_overrides_group_row(self, gid_no_topic):
        """调用方显式传 topic 时仍要求群定义带 topic（防旧群定义被绕过）——
        群定义无 topic 一律拒绝，显式 topic 不能替代群定义。"""
        with pytest.raises(group_swarm.SwarmNoTopicError):
            group_swarm.run_swarm(gid_no_topic, "显式 topic", ["w0"], "v",
                                  runner=_Runner(), idempotency_key="k")


# ═══════════════════════════════════════════════════════════════════
# (6) env 开关：默认关 → 入口不可达
# ═══════════════════════════════════════════════════════════════════

class TestEnvGate:
    def test_run_swarm_blocked_when_env_off(self, gid, monkeypatch):
        monkeypatch.delenv(group_swarm.ENV_GROUP_SWARM, raising=False)
        with pytest.raises(group_swarm.SwarmEnvDisabledError):
            group_swarm.run_swarm(gid, "t", ["w0"], "v", runner=_Runner())

    def test_resume_blocked_when_env_off(self, gid, monkeypatch):
        monkeypatch.delenv(group_swarm.ENV_GROUP_SWARM, raising=False)
        with pytest.raises(group_swarm.SwarmEnvDisabledError):
            group_swarm.swarm_resume(gid, "k", runner=_Runner())

    def test_swarm_enabled_reflects_env(self, monkeypatch):
        monkeypatch.delenv(group_swarm.ENV_GROUP_SWARM, raising=False)
        assert group_swarm.swarm_enabled() is False
        monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
        assert group_swarm.swarm_enabled() is True


# ═══════════════════════════════════════════════════════════════════
# (7) 拓扑：planning root 即时完成 + 机器可读事实写黑板
# ═══════════════════════════════════════════════════════════════════

class TestTopologyFacts:
    def test_root_completes_and_writes_topology_fact(self, gid):
        runner = _Runner(worker_outputs=["a", "b"], verifier_gate="pass")
        res = group_swarm.run_swarm(gid, "排查登录 500", ["w0", "w1"], "v",
                                    runner=runner, idempotency_key="k-topo")
        topo = group_swarm.blackboard_latest(gid)["topology"]
        assert topo["kind"] == group_swarm.SWARM_KIND
        assert topo["goal"] == "排查登录 500"
        assert topo["worker_count"] == 2
        assert topo["idempotency_key"] == "k-topo"
        assert topo["worker_sids"] == ["w0", "w1"]
        assert res["worker_sids"] == ["w0", "w1"]
        assert res["verifier_sid"] == "v"

    def test_worker_facts_recorded_on_blackboard(self, gid):
        runner = _Runner(worker_outputs=["a", "b"], verifier_gate="pass")
        group_swarm.run_swarm(gid, "t", ["w0", "w1"], "v", runner=runner)
        bb = group_swarm.blackboard_latest(gid)
        assert bb["worker_0"]["status"] == "done"
        assert bb["worker_1"]["status"] == "done"
        assert bb["worker_0"]["output_cap"] == "a"

    def test_empty_workers_rejected(self, gid):
        with pytest.raises(ValueError):
            group_swarm.run_swarm(gid, "t", [], "v", runner=_Runner())
        with pytest.raises(ValueError):
            group_swarm.run_swarm(gid, "t", ["w0"], "", runner=_Runner())
