# tests/regress/test_regress_subagent_fail_partial_phase1.py
"""Phase 1 (M3+M5) 验收守卫 — 硬超时/异常路径的 partial 断点必须活到主代理手里。

根因: spawn_subagent 的 output/success 只在 try 内赋值 (spawn.py:555-556),
M3 在 except 分支写的 `output = output or (...)` 读到未赋值局部变量 →
UnboundLocalError 反噬, 把 _fail_partial 断点整个炸掉 — 主代理只拿到
"cannot access local variable 'output'", 既无 state 也无 partial。
修复: spawn.py:516 起与 result 同款提前初始化 output/success。

验收 (2026-10-04 OpenCode 对比计划 Phase 1 第 4 条):
"构造硬超时/异常子代理, 主代理能拿到 partial{rounds_done,phase} 且输出不丢。"

覆盖:
1. 硬超时 (asyncio.TimeoutError) → state=error + partial{rounds_done,phase,error}
2. 运行中异常 (Exception)        → 同上, partial.error 带原始异常文本
3. 已产出 answer 后才异常         → output 不丢 (M3 "输出不丢")
4. task() XML 精确形态            → state 透传真实态 + <partial> 节点 (M5)
5. 端到端: task() ← 硬超时子代理  → 主代理看到 state="error" + <partial>

hermetic: 无真实 LLM — run_react 全 mock, 会话管理器用内存替身。
"""
import asyncio

import pytest

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.types import AgentProfile


class _FakeSession:
    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = "exploring"
        self.result = ""
        self.error = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}


class _FakeSessionManager:
    artifacts_dir = ""

    def __init__(self):
        self._n = 0

    def create(self, **kwargs):
        self._n += 1
        return _FakeSession(f"fake_{self._n}")

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


@pytest.fixture()
def hermetic(monkeypatch):
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())
    return monkeypatch


def _run(coro):
    return asyncio.run(coro)


class TestM3FailurePathsCarryPartial:
    def test_hard_timeout_returns_state_and_partial(self, hermetic):
        async def boom(**kw):
            raise asyncio.TimeoutError()

        hermetic.setattr(react_mod, "run_react", boom)
        out = _run(spawn_mod.spawn_subagent(
            "硬超时探针", profile=AgentProfile.GENERAL, timeout=5))

        assert out["success"] is False
        assert out["state"] == "error"
        assert out["partial"], f"硬超时必须带 partial 断点: {out}"
        assert out["partial"]["phase"] == "blocked"
        assert "error" in out["partial"]
        assert "超时" in out["partial"]["error"]
        assert isinstance(out["partial"]["rounds_done"], int)

    def test_exception_returns_state_and_partial(self, hermetic):
        async def boom(**kw):
            raise RuntimeError("router exploded")

        hermetic.setattr(react_mod, "run_react", boom)
        out = _run(spawn_mod.spawn_subagent(
            "异常探针", profile=AgentProfile.GENERAL, timeout=5))

        assert out["success"] is False
        assert out["state"] == "error"
        assert out["partial"], f"异常路径必须带 partial 断点: {out}"
        assert out["partial"]["phase"] == "blocked"
        assert "router exploded" in out["partial"]["error"]

    def test_late_exception_keeps_produced_output(self, hermetic):
        """M3 "输出不丢": answer 已拿到后校验阶段才炸 → 正文保留 + partial 仍在。"""
        async def returns_ok(**kw):
            return {"success": True, "answer": "已产出的半截报告", "error": "",
                    "iterations": 4, "phase": "acting", "tool_results": []}

        async def extract_boom(task_text):
            raise RuntimeError("extract exploded")

        hermetic.setattr(react_mod, "run_react", returns_ok)
        hermetic.setattr(spawn_mod, "_llm_extract_expected_files", extract_boom)

        out = _run(spawn_mod.spawn_subagent(
            "这个任务描述明显超过五十个字符用来触发 LLM 期望文件清单提取通道"
            "并且会因为提取器爆炸而在校验阶段抛异常",
            profile=AgentProfile.GENERAL, timeout=5))

        assert out["success"] is False
        assert out["state"] == "error"
        assert out["output"] == "已产出的半截报告", "已产出的 output 不得丢"
        assert out["partial"], f"校验期异常同样要有 partial: {out}"
        # result 已在手 → phase 同步块保留真实相位 (spawn.py:703), 不落 blocked 兜底
        assert out["partial"]["phase"] == "acting"


class TestM5TaskXml:
    def test_task_xml_is_exact_for_partial_session(self, hermetic):
        """state 透传真实 session.state, 且 <partial> 节点逐字符精确 (M5)。"""

        async def fake_spawn_subagent(**kw):
            return {"success": False, "output": "做到一半", "session_id": "s_idle_9",
                    "error": "子代理 60s 无有效活动 (idle timeout)", "elapsed": 61.0,
                    "artifacts_dir": "", "state": "idle_timeout",
                    "partial": {"rounds_done": 3, "phase": "blocked",
                                "error": "子代理 60s 无有效活动 (idle timeout)"}}

        hermetic.setattr(spawn_mod, "spawn_subagent", fake_spawn_subagent)
        # L2 LLM 通道强制落到机械兜底 → 本守卫必须确定性, 不依赖 ambient LLM router
        async def _no_llm_last_words(_h, **_kw):
            return None
        hermetic.setattr(spawn_mod, "_llm_last_words", _no_llm_last_words)

        # 2026-10-29 迁移 (手写认知块 P0): 子代理收尾多出 <cognitive_handoff> 节点
        # (known/open/next) + 失败路径多一句"接着干/定点补"消费规则。语义变更是
        # 用户拍板项, 故本守卫按新形态逐字符锁死, 防后续改动悄悄漂移。
        async def _no_llm_handoff_v2(_h, **_kw):
            return None
        hermetic.setattr(spawn_mod, "_llm_handoff_v2", _no_llm_handoff_v2)
        hermetic.delenv("XIAOLEI_HANDOFF_MODE", raising=False)
        out = _run(spawn_mod.task("探针任务", agent="general"))

        assert out["success"] is False
        assert out["output"] == (
            '<task id="s_idle_9" state="idle_timeout">\n'
            '<summary>做到一半</summary>\n'
            '<task_result>\n做到一半\n</task_result>\n'
            '\n'
            '<partial>\n'
            'rounds_done=3\n'
            'phase=blocked\n'
            'error=子代理 60s 无有效活动 (idle timeout)\n'
            '</partial>\n'
            '\n'
            '<subagent_handoff state="idle_timeout" session_id="s_idle_9">\n'
            '<original_task>探针任务</original_task>\n'
            '<did_read>\n'
            '  <did_read/>(无读记录)\n'
            '</did_read>\n'
            '<did_write>\n'
            '  <did_write/>(无写记录)\n'
            '</did_write>\n'
            '<cognitive_handoff>\n'
            '<known>\n'
            '  - 无任何读/写记录(止于 state=idle_timeout), 没有可交接的实质结论。\n'
            '</known>\n'
            '<open>\n'
            '  - 原任务未竟: 探针任务\n'
            '  - 中断原因: 子代理 60s 无有效活动 (idle timeout)\n'
            '</open>\n'
            '<next>\n'
            '  - 没有可复用的读记录; 需要过程细节查 read_agent_history(session_id=&quot;s_idle_9&quot;)。\n'
            '</next>\n'
            '</cognitive_handoff>\n'
            '<last_words>\n'
            '子代理止于 state=idle_timeout: 原任务 [探针任务]\n已读 [无] 已写 [无]。主代理应接续未完成部分, 复用上方读/写, 不要重做已探明的文件。完整探查流水用 read_agent_history(session_id=&quot;s_idle_9&quot;) 回查, 别凭此从头重做。\n'
            '</last_words>\n'
            '</subagent_handoff>\n'
            '\n→ 子代理未正常完成。用 read_agent_history(session_id="s_idle_9") 查它已完成的探查流水再接上，不要用同样的探查从头重做。已完成的读/写见上方 <subagent_handoff>，直接续做未竟部分即可。\n'
            '→ 先看 <cognitive_handoff>：known=子代理已确认的结论，open=未竟部分。'
            '**直接基于 known 干活，open 项按 next 补做；只有 known 与你的交付冲突时'
            '才定点 read_file 复核，禁止从头重读 did_read 清单，也禁止原样重派子代理。**\n'
            '</task>'
        )

    def test_task_xml_omits_partial_when_success(self, hermetic):
        async def fake_spawn_subagent(**kw):
            return {"success": True, "output": "done", "session_id": "s_ok",
                    "error": None, "elapsed": 1.0, "artifacts_dir": "",
                    "state": "completed", "partial": None}

        hermetic.setattr(spawn_mod, "spawn_subagent", fake_spawn_subagent)
        out = _run(spawn_mod.task("探针任务", agent="general"))

        assert out["success"] is True
        assert "<partial>" not in out["output"]
        assert 'state="completed"' in out["output"]


class TestPhase1EndToEndAcceptance:
    def test_hard_timeout_subagent_reaches_main_agent_as_partial(self, hermetic):
        """Phase 1 验收句的端到端形态: task() ← 硬超时子代理 → state + partial 齐。"""
        async def boom(**kw):
            raise asyncio.TimeoutError()

        hermetic.setattr(react_mod, "run_react", boom)
        out = _run(spawn_mod.task("硬超时端到端探针", agent="general", timeout=5))

        assert out["success"] is False
        xml = out["output"]
        assert 'state="error"' in xml, f"硬超时态必须对外可辨: {xml}"
        assert "<partial>" in xml, f"主代理必须拿到 partial 节点: {xml}"
        assert "rounds_done=" in xml
        assert "phase=blocked" in xml
        assert "<task_result>" in xml
