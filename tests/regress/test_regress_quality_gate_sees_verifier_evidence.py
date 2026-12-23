"""回归守卫: 质检员看得到「本会话验证器事实」
(2026-11-10, 小雷考题真跑 3c4e3872 现场)

现场: 小雷跑 `bash check_01_sha-puzzle.sh` 拿到返回 0 + `1 passed`，收尾答复
只写「pytest 全绿」没贴日志 → 质检员判 FAIL:
  "输出声称运行 PYTEST 全绿，但未展示具体的测试输出日志或结果详情"
日志明明在账本里，只是没进质检 prompt → 白催两轮。

修法（react_core）:
  ① 新增 `_verification_evidence_for_prompt(ctx)`：把 verify_claim 账本里
     **最后一次**验证器运行压成「判定/命令/证据行」喂给质检员。
  ② `_ai_quality_check(content, task, evidence)`：有事实才加
     <本会话验证器事实> 段落 + 一条"以事实为准"的判定规则。
     没事实时 prompt 与旧版逐字一致（不撞既有守卫、不放松"没跑就别吹"）。

红线：没有事实时，"声称测试通过"仍必须能被判 FAIL —— 事实缺失不豁免。
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.agents.react_core as rc

CHECK_CMD = "bash /Users/Admin/Desktop/小雷考题/local_patch/check_01_sha-puzzle.sh 2>&1"


def _run_shell(command, text, success=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": success,
        "result": {"content": [{"text": text}]},
    }


class _TmpCtx:
    def __init__(self, tool_results):
        self.tool_results = tool_results


class TestEvidenceHelper:
    """① 账本 → 质检员看的短文本。"""

    def test_evidence_from_passing_run(self):
        ctx = _TmpCtx([_run_shell(CHECK_CMD, "1 passed in 0.02s")])
        ev = rc._verification_evidence_for_prompt(ctx)
        assert ev, "跑到过验证器就必须给出事实"
        assert "pass" in ev
        assert "check_01_sha-puzzle.sh" in ev
        assert "1 passed" in ev

    def test_no_verifier_run_means_empty(self):
        ctx = _TmpCtx([_run_shell("ls -la /tmp", "a b c")])
        assert rc._verification_evidence_for_prompt(ctx) == ""

    def test_failed_run_reported_as_fail(self):
        ctx = _TmpCtx([_run_shell(CHECK_CMD, "1 failed, 0 passed in 0.05s")])
        ev = rc._verification_evidence_for_prompt(ctx)
        assert "fail" in ev

    def test_broken_ctx_does_not_raise(self):
        class Boom:
            @property
            def tool_results(self):
                raise RuntimeError("boom")

        assert rc._verification_evidence_for_prompt(Boom()) == ""


def _capture_prompt(evidence: str = "") -> str:
    """跑一次 _ai_quality_check, 抓它真正发出去的 prompt。"""
    seen = {}

    router = MagicMock()
    router.is_available.return_value = True

    async def _chat(messages, **kw):
        seen["prompt"] = messages[0]["content"]
        return "PASS"

    router.chat = AsyncMock(side_effect=_chat)

    import core.engine.llm_backend as lb
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lb, "get_llm_router", lambda: router)
        asyncio.run(rc._ai_quality_check("任务做完了，pytest 全绿。",
                                        task="跑批改脚本，pytest 全绿才算过关",
                                        evidence=evidence))
    return seen.get("prompt", "")


class TestPromptCarriesEvidence:
    """② 有事实 → prompt 带段落 + 规则。"""

    def test_prompt_has_fact_block(self):
        p = _capture_prompt("判定: pass\n命令: bash check_01.sh\n证据行: 1 passed")
        assert "<本会话验证器事实>" in p
        assert "1 passed" in p
        assert "以【本会话验证器事实】为准" in p

    def test_prompt_without_evidence_unchanged(self):
        p = _capture_prompt("")
        assert "<本会话验证器事实>" not in p
        assert "以【本会话验证器事实】为准" not in p
        # 旧段落必须在（防止顺手删掉任务/输出结构）
        assert "<任务>" in p and "<输出>" in p

    def test_evidence_truncated(self):
        p = _capture_prompt("x" * 5000)
        assert len(p) < 8000, "事实段落必须截断，别把输出挤掉"


class TestFloorNotLoosened:
    """红线：没跑过验证器时，"声称通过"仍按普通规则判（不是自动放行）。"""

    def test_no_evidence_prompt_has_no_exemption(self):
        p = _capture_prompt("")
        assert "不要" not in p or "不要因为不够长就判 FAIL" in p
        assert "证据" not in p.split("<任务>")[0].replace("判定规则", "")
