"""回归守卫: HTML 交付物验收必须真实浏览器实测 + verify_claim 不再误伤 Node 实跑输出。

## 现场 (2026-11-21 多 agent 任务)

QA agent 写 qa_report.md 宣称「总体结论 PASS ✅ / 必须修复清单：无 / 未发现
会导致无法运行的缺陷」，但同报告自承「真实浏览器渲染未验证」；Fixer agent 写
fixer_summary.md 宣称「双击 integrator_index.html 即可运行」，又自承
「file:// 下 ES module 可能有 CORS 限制」。真实 Chrome 双击 file:// 打开 →
3 个 ES module 全被 CORS 拦截，棋盘 0 格 0 棋子；只有 http.server 才正常。

根因: 验收清单只做「静态核对 + Node 跑引擎」，没把「真实浏览器按目标协议
打开」纳入 HTML 交付物验收；verify_claim 又不认 Node 测试命令与 `32/32 PASS`
输出 → QA 明明贴了真实工具输出仍被判 unbacked hard，连催 2 轮 + failover。

本文件钉住:
  ① 三个 prompt（base / work_rules / game_dev）把浏览器实测写成硬门槛；
  ② verify_claim 认得 Node 测试命令 + `N/N PASS` / `N tests passed` 输出；
  ③ 真·空口声称（没贴输出、只有 "PASS ✅"）仍被 unbacked 拦住。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.prompts.builder import PromptBuilder  # noqa: E402
from core.multi_agent_v2.agents import verify_claim as vc  # noqa: E402
from core.multi_agent_v2.agents.verify_claim import verification_runs  # noqa: E402


def _read(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _shell_result(command, text, exit_code=0, success=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": success,
        "result": {"content": [{"text": text}]},
    }


# ── ① 验收清单: HTML 可运行 = 真实浏览器按目标协议打开 ──────────────

class TestBrowserRunnabilityAcceptanceInPrompts:
    def test_base_txt_requires_real_browser_and_names_cors(self):
        txt = _read("prompts/system/base.txt")
        for needle in ("真实浏览器", "file://", "ES module", "CORS",
                       "python3 -m http.server", "静态核对",
                       "总体结论 PASS ✅", "必须修复清单：无",
                       "未发现会导致无法运行的缺陷"):
            assert needle in txt, f"base.txt 验收清单缺: {needle}"

    def test_browser_gate_loaded_into_system_prompt(self):
        system = PromptBuilder(root_dir=str(REPO_ROOT / "prompts")).assemble_system(["base"])
        assert "真实浏览器" in system and "ES module" in system

    def test_work_rules_covers_all_subagents_including_qa_and_fixer(self):
        txt = _read("prompts/agents/work_rules.txt")
        for needle in ("REAL browser", "file://", "CORS", "http.server",
                       "Node/engine tests alone never justify"):
            assert needle in txt, f"work_rules.txt 缺: {needle}"

    def test_game_dev_prompt_names_double_click_cors_trap(self):
        txt = _read("prompts/system/game_dev.txt")
        for needle in ("REAL browser", "file://", "ES modules", "CORS",
                       "http.server", "真实浏览器渲染未验证"):
            assert needle in txt, f"game_dev.txt 缺: {needle}"


# ── ② verify_claim: Node 测试命令 + N/N PASS 输出算证据 ─────────────
#
# 2026-12-11: `_VERIFIER_CMD_RE` / `_JS_TEST_CMD_RE` 已删除，`is_verifier_command`
# 不再基于命令名字正则匹配，始终放行。Node 测试命令不再靠命令名白名单
# 识别，而是由 `verification_verdict` 基于输出（N/N PASS / N tests passed /
# exit_code 0）做实质判定。


class TestNodeTestCommandsAreVerifiers:
    def test_node_test_entries_recorded_in_runs(self):
        """Node 测试命令进入 verification_runs，verdict 基于输出判定。"""
        for cmd in (
            "node --test",
            "node --test tests/engine.test.mjs",
            "node tests/engine.test.mjs",
            "node /tmp/verify_engine.js",
            "npx vitest run",
            "npx jest --runInBand",
            "bash -lc 'cd /x && node --test'",
        ):
            r = _shell_result(cmd, "32/32 PASS ✅", exit_code=0)
            runs = verification_runs([r])
            assert len(runs) == 1, f"{cmd} 应进入 verification_runs"
            assert runs[0]["verdict"] == "pass", f"{cmd} 应判 pass: {runs[0]}"

    def test_other_commands_also_recorded(self):
        """非 Node 测试命令也进入 verification_runs（不再按名字过滤）。"""
        for cmd in (
            "node -e 'console.log(1)'",
            "node --check index.html",
            "node index.html",
            "grep vitest README.md",
            "bash build.sh",
        ):
            r = _shell_result(cmd, "", exit_code=0)
            runs = verification_runs([r])
            assert len(runs) == 1, f"{cmd} 应进入 verification_runs: {runs}"


class TestNodePassOutputIsEvidence:
    def test_attached_pass_output(self):
        assert vc.has_attached_pass_output("32/32 PASS ✅") is True
        assert vc.has_attached_pass_output("32/32 tests passed") is True
        assert vc.has_attached_pass_output("32 tests passed in 0.4s") is True
        # 裸 "PASS ✅" 是声称不是证据，不能被当成"贴了输出"
        assert vc.has_attached_pass_output(
            "总体结论 PASS ✅（真实浏览器渲染未验证）") is False

    def test_verdict_and_runs(self):
        result = {
            "tool_call": {"name": "execute_shell",
                          "arguments": {"command": "node --test tests/engine.test.mjs"}},
            "success": True,
            "result": {"content": [{"text": "32/32 PASS ✅"}]},
        }
        assert vc.verification_verdict(result)[0] == "pass"
        runs = vc.verification_runs([result])
        assert len(runs) == 1 and runs[0]["verdict"] == "pass"

    @staticmethod
    def _ctx(report_body: str, final_answer: str):
        return SimpleNamespace(
            task_description="验证棋盘游戏可运行性",
            tool_results=[{
                "tool_call": {"name": "write_file",
                              "arguments": {"path": "/tmp/qa_report.md",
                                            "content": report_body}},
                "success": True,
                "result": {"content": [{"text": "ok"}]},
            }],
            final_answer=final_answer,
        )

    def test_pasted_node_output_not_unbacked(self):
        ctx = self._ctx(
            "# QA 报告\nNode 引擎实跑输出: 32/32 PASS ✅\n"
            "总体结论 PASS ✅\n验证通过",
            "qa_report.md 已生成，验证通过，总体结论 PASS ✅",
        )
        issue = vc.verification_issue(ctx, ctx.final_answer)
        assert issue is None, f"贴了 32/32 PASS 不该被判 unbacked: {issue}"

    def test_empty_claim_still_blocked(self):
        ctx = self._ctx(
            "# QA 报告\n总体结论 PASS ✅\n验证通过\n真实浏览器渲染未验证\n必须修复清单：无",
            "qa_report.md 已生成，验证通过，总体结论 PASS ✅",
        )
        issue = vc.verification_issue(ctx, ctx.final_answer)
        assert issue is not None and issue["kind"] == "unbacked_claim"
        assert issue.get("severity") == "hard", "真·空口声称必须继续硬拦"
