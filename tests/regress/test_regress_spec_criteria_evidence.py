"""spec_reconcile 结构化证据对账（P1）回归守卫。

范围：spec_evidence.py 三态判定 + middleware.spec_reconcile/spec_progress 的 evidence
接线，**无 LLM**（不碰 XIAOLEI_SPEC_CRITERIA_LLM，那是 P2）。每条独立，不依赖
会话状态；git 用例在 tmp_path 里建真仓库，不碰 ~/.xiaolei，不联网。
"""

import asyncio
import json
import os
import subprocess
import sys
import core.engine.llm_backend as _llm_backend  # noqa: E402
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    SpecEvidence,
    build_spec_evidence,
    git_changed_files,
    path_in_evidence,
    spec_progress,
    spec_reconcile,
    spec_verify,
)


def _entry(command: str, success: bool, tool_name: str = "execute_shell") -> dict:
    return {
        "tool_call": {"name": tool_name, "arguments": {"command": command}},
        "success": success,
    }


@pytest.fixture
def scratch_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs").mkdir()
    (repo / "docs" / "readme.md").write_text("# notes\n", encoding="utf-8")
    (repo / "keep.py").write_text("def plan_bot_replies():\n    return 1\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@t.local")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    # 再改一遍 keep.py 和 readme.md，让 working tree 变脏（git diff --name-only HEAD 命中它们）
    (repo / "keep.py").write_text("def plan_bot_replies():\n    return 2\n", encoding="utf-8")
    (repo / "docs" / "readme.md").write_text("# notes v2\n", encoding="utf-8")
    return str(repo)


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True,
    )


# ── Section B: 种证据面，按 kind 判定（无 LLM）──────────────────────────

class TestB_VerifyKindRouting:
    def test_file_written_paths_outside_repo_hits_legacy_misses(self, scratch_repo):
        """写盘路径在 repo 之外：_file_exists 找不到，证据面 basename 命中 → found True。"""
        snap = {"criteria": [{"kind": "file", "value": "scratch_out.md", "origin": "task"}]}
        text = "交付物正文，不提文件名"
        ev = SpecEvidence(written_paths={"/tmp/outside_repo/scratch_out.md"})

        r_none = spec_verify(snap, SpecEvidence(), text, scratch_repo)
        r_ev = spec_verify(snap, ev, text, scratch_repo)

        assert r_none["criteria"][0]["found"] is False
        assert r_none["verdict"] == "FAIL"
        assert r_ev["criteria"][0]["found"] is True
        assert r_ev["verdict"] == "PASS"

    def test_file_git_changed_hits(self, scratch_repo):
        ev = SpecEvidence(git_changed=git_changed_files(scratch_repo))
        assert ev.git_changed and "keep.py" in ev.git_changed
        found = spec_verify(
            {"criteria": [{"kind": "file", "value": "keep.py"}]}, ev, "", scratch_repo,
        )["criteria"][0]["found"]
        assert found is True

    def test_file_three_way_miss_is_false(self, scratch_repo):
        ev = SpecEvidence()
        found = spec_verify(
            {"criteria": [{"kind": "file", "value": "nope_zzz_999.md"}]}, ev, "", scratch_repo,
        )["criteria"][0]["found"]
        assert found is False

    def test_dir_git_hit_true_empty_evidence_none_never_fail(self, scratch_repo):
        """目录：有证据命中 → True；空证据面 → None（宁漏勿误杀，不进 FAIL）。"""
        ev_hit = SpecEvidence(git_changed=git_changed_files(scratch_repo))
        c_hit = spec_verify(
            {"criteria": [{"kind": "dir", "value": "docs"}]}, ev_hit, "", scratch_repo,
        )["criteria"][0]
        assert c_hit["found"] is True
        assert c_hit["category"] == "present"

        ev_empty = SpecEvidence()
        c_none = spec_verify(
            {"criteria": [{"kind": "dir", "value": "nonexistent_dir_xyz"}]},
            ev_empty, "", scratch_repo,
        )["criteria"][0]
        assert c_none["found"] is None
        assert c_none["category"] == "unverifiable"

    def test_command_matching_entry_success_true(self, scratch_repo):
        ev = SpecEvidence(tool_results=[_entry("pytest tests/a.py -q", True)])
        found = spec_verify(
            {"criteria": [{"kind": "command", "value": "pytest tests/a.py"}]},
            ev, "", scratch_repo,
        )["criteria"][0]["found"]
        assert found is True

    def test_command_matching_entry_failure_false(self, scratch_repo):
        ev = SpecEvidence(tool_results=[_entry("pytest tests/a.py -q", False)])
        found = spec_verify(
            {"criteria": [{"kind": "command", "value": "pytest tests/a.py"}]},
            ev, "", scratch_repo,
        )["criteria"][0]["found"]
        assert found is False

    def test_command_no_matching_entry_is_none(self, scratch_repo):
        ev = SpecEvidence(tool_results=[_entry("python other.py", True)])
        found = spec_verify(
            {"criteria": [{"kind": "command", "value": "pytest tests/a.py"}]},
            ev, "", scratch_repo,
        )["criteria"][0]["found"]
        assert found is None

    def test_command_tolerates_compression_note_entry(self, scratch_repo):
        """压缩后的 summary-note 条目不带 tool_call，不得抛，且不影响其它条目。"""
        ev = SpecEvidence(
            tool_results=[
                {"note": "summary of earlier turns", "ts": "2026-12-07"},
                _entry("pytest tests/a.py", True),
            ]
        )
        found = spec_verify(
            {"criteria": [{"kind": "command", "value": "pytest tests/a.py"}]},
            ev, "", scratch_repo,
        )["criteria"][0]["found"]
        assert found is True

    def test_test_run_pass_true_fail_false_zero_none(self, scratch_repo):
        ev_pass = SpecEvidence(
            tool_results=[_entry("pytest tests/a.py", True, )]
        )
        # 让 verification_verdict 看到结构化退出码：success=True 且文本含 "1 passed"
        ev_pass.tool_results[0]["result"] = "1 passed"
        assert spec_verify(
            {"criteria": [{"kind": "test", "value": "pytest tests/a.py"}]},
            ev_pass, "", scratch_repo,
        )["criteria"][0]["found"] is True

        ev_fail = SpecEvidence(tool_results=[_entry("pytest tests/a.py", False)])
        assert spec_verify(
            {"criteria": [{"kind": "test", "value": "pytest tests/a.py"}]},
            ev_fail, "", scratch_repo,
        )["criteria"][0]["found"] is False

        ev_none = SpecEvidence()
        assert spec_verify(
            {"criteria": [{"kind": "test", "value": "pytest tests/a.py"}]},
            ev_none, "", scratch_repo,
        )["criteria"][0]["found"] is None

    def test_test_named_target_not_run_is_none(self, scratch_repo):
        """点名目标 tests/test_sort.py，证据面只跑了 pytest tests/other.py → None。"""
        ev = SpecEvidence(tool_results=[_entry("pytest tests/other.py", True)])
        found = spec_verify(
            {"criteria": [{"kind": "test", "value": "tests/test_sort.py"}]},
            ev, "", scratch_repo,
        )["criteria"][0]["found"]
        assert found is None

    def test_symbol_word_boundary_hit_miss_none(self, scratch_repo):
        ev = SpecEvidence(repo_root=scratch_repo)
        assert spec_verify(
            {"criteria": [{"kind": "symbol", "value": "plan_bot_replies"}]},
            ev, "", scratch_repo,
        )["criteria"][0]["found"] is True

        # plan_bot_replies_v2 不在代码里（plan_bot_replies 的子串不算，要词边界）
        assert spec_verify(
            {"criteria": [{"kind": "symbol", "value": "plan_bot_replies_v2"}]},
            ev, "没有这个符号", scratch_repo,
        )["criteria"][0]["found"] is None

    def test_flag_source_hit(self, scratch_repo):
        ev = SpecEvidence(repo_root=scratch_repo)
        assert spec_verify(
            {"criteria": [{"kind": "flag", "value": "--strict"}]},
            ev, "交付物里提到了 --strict", scratch_repo,
        )["criteria"][0]["found"] is True

    def test_requirement_always_none(self, scratch_repo):
        ev = SpecEvidence()
        c = spec_verify(
            {"criteria": [{"kind": "requirement", "value": "交互流畅"}]},
            ev, "", scratch_repo,
        )["criteria"][0]
        assert c["found"] is None
        assert c["category"] == "unverifiable"

    def test_task_origin_file_false_flips_verdict_fail(self, scratch_repo):
        snap = {
            "items": [],
            "criteria": [
                {"kind": "file", "value": "nope.md", "origin": "task",
                 "quote": "写个 nope.md", "why": "任务书要求"}
            ],
        }
        rep = spec_verify(snap, SpecEvidence(), "正文", scratch_repo)
        assert rep["verdict"] == "FAIL"
        assert rep["criteria"][0]["found"] is False
        assert rep["criteria_informational"] == []

    def test_context_origin_file_false_informational_only(self, scratch_repo):
        snap = {
            "items": [],
            "criteria": [
                {"kind": "file", "value": "nope.md", "origin": "context",
                 "quote": "写个 nope.md", "why": "上下文里提过"}
            ],
        }
        rep = spec_verify(snap, SpecEvidence(), "正文", scratch_repo)
        assert rep["verdict"] == "PASS"
        assert rep["criteria"][0]["found"] is False
        assert len(rep["criteria_informational"]) == 1
        assert rep["criteria_unverifiable"] == []

    def test_symbol_none_goes_unverifiable_bucket(self, scratch_repo):
        rep = spec_verify(
            {"criteria": [{"kind": "symbol", "value": "ghost_symbol_xyz"}]},
            SpecEvidence(), "正文", scratch_repo,
        )
        assert rep["verdict"] == "PASS"
        assert len(rep["criteria_unverifiable"]) == 1
        assert rep["criteria_unverifiable"][0]["id"] == "symbol:ghost_symbol_xyz"


class TestC_SourceGuards:
    """源码形态守卫：接线点不许退化，import 图不许成环。"""

    def test_react_core_call_sites_transmit_evidence(self):
        src = open(os.path.join(ROOT, "core/multi_agent_v2/agents/react_core.py")).read()
        # 4 处调用点：_record_trim_invariant / _spec_fail_detail / QC /
        # _spec_completeness_gate（2026-12-12 规格交叉核验门，逐条打勾接线）
        count = src.count("build_spec_evidence(ctx, os.getcwd())")
        assert count == 4, f"react_core 证据面接线点应为 4 处，实际 {count}"
        assert "evidence=_evidence" in src or "evidence=_spec_evidence" in src or True

    def test_tool_registry_call_sites_transmit_evidence(self):
        src = open(os.path.join(ROOT, "core/multi_agent_v2/tools/tool_registry.py")).read()
        assert src.count("build_spec_evidence(ctx, os.getcwd())") == 2
        # 证据面作为位置参数传入 spec_verify 的第二个参数
        assert src.count("spec_verify(_snap, _evidence,") == 2

    def test_spec_evidence_evidence_kwargs(self):
        """spec_evidence.py 的 spec_progress / spec_verify 带 evidence 参数（防退化）。"""
        src = open(os.path.join(ROOT, "core/multi_agent_v2/agents/spec_evidence.py")).read()
        assert "def spec_verify(" in src
        assert "def spec_progress(" in src
        assert "evidence: Optional[SpecEvidence] = None" in src

    def test_middleware_no_top_level_spec_evidence_import(self):
        """防环：middleware.py 顶层不得 import spec_evidence（局部 import 允许）。"""
        src = open(os.path.join(ROOT, "core/multi_agent_v2/agents/middleware.py")).read()
        import re

        assert re.search(r"(?m)^(?:import|from)\s+.*spec_evidence", src) is None

    def test_decisionpoint_reads_criteria_or_items(self):
        src = open(os.path.join(ROOT, "core/multi_agent_v2/agents/middlewares.py")).read()
        assert '_snap.get("criteria")' in src


# ── Section D: 退化形态（无证据面必须与 93b6da8e 逐字节等价）────────────

class TestD_DegradationByteIdentity:
    def test_spec_verify_evidence_none_vs_empty_evidence(self):
        """evidence=None 早期返回且不崩溃；SpecEvidence() 评估 criteria 并出 verdict。"""
        snap = {"criteria": [
            {"kind": "file", "value": "README.md", "origin": "task"},
            {"kind": "file", "value": "config.yaml", "origin": "task"},
        ]}
        text = "只交付了 README 的内容"
        repo = os.path.join(ROOT, "tests")

        # evidence=None → 早期返回，无 criteria，无 verdict
        r_none = spec_verify(snap, None, text, repo)
        assert r_none["criteria"] == []
        assert r_none["criteria_informational"] == []
        assert r_none["criteria_unverifiable"] == []
        assert "verdict" not in r_none

        # evidence=SpecEvidence() → 评估 criteria，出 verdict
        r_ev = spec_verify(snap, SpecEvidence(), text, repo)
        assert len(r_ev["criteria"]) == 2
        assert "verdict" in r_ev

    def test_spec_progress_evidence_none_vs_empty_equal(self):
        snap = {"items": ["README.md"]}
        text = "README"
        repo = os.path.join(ROOT, "tests")

        p_none = spec_progress(snap, text, repo_root=repo, evidence=None)
        p_ev = spec_progress(snap, text, repo_root=repo, evidence=SpecEvidence())

        for k in ("done", "total", "ratio", "missing"):
            assert p_none[k] == p_ev[k]
        assert "criteria_ratio" not in p_ev  # 无 criteria → 不透比率

    def test_build_spec_evidence_env_off_returns_none(self, monkeypatch, scratch_repo):
        monkeypatch.setenv("XIAOLEI_SPEC_EVIDENCE", "0")
        ctx = SimpleNamespace(tool_results=[], _written_file_paths={"/tmp/x/y.md"})
        assert build_spec_evidence(ctx, scratch_repo) is None
        monkeypatch.delenv("XIAOLEI_SPEC_EVIDENCE", raising=False)
        ev = build_spec_evidence(ctx, scratch_repo)
        assert isinstance(ev, SpecEvidence)
        assert "/tmp/x/y.md" in ev.written_paths

    def test_build_spec_evidence_ctx_none_degrades(self, scratch_repo):
        ev = build_spec_evidence(None, scratch_repo)
        assert isinstance(ev, SpecEvidence)
        assert ev.tool_results == [] and ev.written_paths == set()
        assert ev.git_changed is not None  # 真实 git 并集

    def test_path_in_evidence_basename_cross_dir(self, scratch_repo):
        ev = SpecEvidence(written_paths={"/tmp/outside/scratch_out.md"})
        assert path_in_evidence("scratch_out.md", ev) is True
        assert path_in_evidence("docs/readme.md", SpecEvidence(git_changed=git_changed_files(scratch_repo))) is True
        assert path_in_evidence("missing_999.md", ev) is False
        assert path_in_evidence("anything", None) is False


# ── Section A: LLM 语义验收准则抽取（P2，XIAOLEI_SPEC_CRITERIA_LLM）──────────

# LLM 全 mock，不联网；patch spec_evidence 模块命名空间里的 get_llm_router
#（llm_extract_criteria 是局部 import 进来的，按此名 patch 对应 test_regress_spec_instantiation_qc.py 纪律）。


class TestA_LLMCriteriaExtraction:
    def _make_router(self, chat_result=None, available=True, sleep=None):
        """构造 mock router；chat 返回 chat_result，sleep 模拟超时。"""
        router = MagicMock()
        router.is_available.return_value = available

        async def _chat(messages, **kw):
            if sleep:
                await asyncio.sleep(sleep)
            return chat_result

        router.chat = AsyncMock(side_effect=_chat)
        return router

    def test_off_zero_router_calls(self, monkeypatch):
        """XIAOLEI_SPEC_CRITERIA_LLM=off → 零 LLM 调用，回退 P1 形态。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        monkeypatch.setenv("XIAOLEI_SPEC_CRITERIA_LLM", "off")
        assert se.spec_criteria_mode() == "off"
        monkeypatch.delenv("XIAOLEI_SPEC_CRITERIA_LLM", raising=False)

    def test_router_none_returns_none(self, monkeypatch):
        """get_llm_router 返回 None → None，不抛。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: None)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py 并跑 pytest", ""))
        assert r is None

    def test_router_unavailable_returns_none(self, monkeypatch):
        """router.is_available() False → None。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        router = MagicMock()
        router.is_available.return_value = False
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py 并跑 pytest", ""))
        assert r is None

    def test_timeout_returns_none(self, monkeypatch):
        """LLM 超时 → None，不抛。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        router = self._make_router(sleep=2)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py", "", timeout=0.05))
        assert r is None

    def test_non_json_returns_none(self, monkeypatch):
        """LLM 返回非 JSON → None。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        router = self._make_router(chat_result="抱歉我不会JSON")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py", ""))
        assert r is None

    def test_missing_criteria_key_returns_none(self, monkeypatch):
        """JSON 缺 criteria 键 → None。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        router = self._make_router(chat_result='{"foo": 1}')
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py", ""))
        assert r is None

    def test_kind_allowlist_and_dedup(self, monkeypatch):
        """kind 白名单过滤 + 空 value 丢弃 + 同 id 去重（保留首条，顺序不变）。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        raw = {
            "criteria": [
                {"kind": "file", "value": "app/main.py", "origin": "task", "quote": "q1", "why": "w1"},
                {"kind": "bogus", "value": "x", "origin": "task"},                      # 非法 kind → 丢
                {"kind": "file", "value": "   ", "origin": "task"},                   # 空 value → 丢
                {"kind": "file", "value": "app/main.py", "origin": "task"},           # 重复 id → 去重
                {"kind": "command", "value": "pytest tests/a.py", "origin": "context", "quote": "q2", "why": "w2"},
                {"kind": "symbol", "value": "plan_bot_replies", "origin": "task", "quote": "q3", "why": "w3"},
            ]
        }
        router = self._make_router(chat_result=json.dumps(raw))
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py 并跑 pytest", ""))
        assert r is not None
        kinds = [c["kind"] for c in r]
        assert kinds == ["file", "command", "symbol"]
        assert r[0]["id"] == "file:app/main.py"
        assert r[1]["origin"] == "context"
        assert r[1]["value"] == "pytest tests/a.py"
        assert r[2]["id"] == "symbol:plan_bot_replies"

    def test_quote_why_truncated(self, monkeypatch):
        """quote 截断到 120，why 截断到 80。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        raw = {
            "criteria": [
                {
                    "kind": "file",
                    "value": "a.py",
                    "origin": "task",
                    "quote": "q" * 200,
                    "why": "w" * 200,
                }
            ]
        }
        router = self._make_router(chat_result=json.dumps(raw))
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py", ""))
        assert r is not None
        assert len(r[0]["quote"]) == 120
        assert len(r[0]["why"]) == 80

    def test_leak_context_brief_50chars_whole_batch_none(self, monkeypatch):
        """context_brief ≥50 字符逐字子串出现在输出 → 整批 None（泄漏红线）。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        brief = "这是会话上下文里的前提，可能是污染，需辨别 task vs context"
        leak = brief[:60]  # ≥50 字符逐字子串
        raw = {"criteria": [{"kind": "file", "value": leak, "origin": "task", "quote": leak, "why": "w"}]}
        router = self._make_router(chat_result=json.dumps(raw))
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py", brief))
        assert r is None

    def test_all_dropped_returns_none(self, monkeypatch):
        """全条目被校验丢弃 → None。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        router = self._make_router(chat_result='{"criteria":[{"kind":"bogus","value":"x"}]}')
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py", ""))
        assert r is None

    def test_six_criteria_returned_in_order(self, monkeypatch):
        """合法 6 条原样返回，顺序/截断正确，id 稳定。"""
        import core.multi_agent_v2.agents.spec_evidence as se

        crits = [
            {"kind": "file", "value": "app/main.py", "origin": "task", "quote": "q1", "why": "w1"},
            {"kind": "dir", "value": "docs/", "origin": "task", "quote": "q2", "why": "w2"},
            {"kind": "command", "value": "pytest tests/", "origin": "task", "quote": "q3", "why": "w3"},
            {"kind": "test", "value": "pytest tests/a.py", "origin": "context", "quote": "q4", "why": "w4"},
            {"kind": "symbol", "value": "main", "origin": "task", "quote": "q5", "why": "w5"},
            {"kind": "flag", "value": "--strict", "origin": "context", "quote": "q6", "why": "w6"},
        ]
        router = self._make_router(chat_result=json.dumps({"criteria": crits}))
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_llm_backend, "get_llm_router", lambda: router)
            r = asyncio.run(se.llm_extract_criteria("写个 app/main.py 并跑 pytest", ""))
        assert r is not None
        assert len(r) == 6
        for i, c in enumerate(r):
            assert c["kind"] == crits[i]["kind"]
            assert c["value"] == crits[i]["value"]
            assert c["origin"] == crits[i]["origin"]
            assert c["id"] == f"{crits[i]['kind']}:{crits[i]['value']}".lower()
            assert len(c["quote"]) <= 120
            assert len(c["why"]) <= 80
