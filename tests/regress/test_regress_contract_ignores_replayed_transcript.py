r"""回归: `-c` 回放的上次对话不许冒充"本次任务要求写文件"（2026-10-26）。

现场 (端到端实测, Python 修好后第一次跑通):
    断点任务是 "把上次算出的那个数字加 1，写进 <abs>/choice-test.md"。
    模型输出 41→42 并真的写成功 (`✅ 已写入文件: ... (3 字符)`), 但收尾仍报
        ⚠️ 完成契约未满足：缺少必需文件: choice-test.md
        exit_reason = completion_contract_unmet

根因:
    `-c` 续接会把上次会话的真实对话拼进 `ctx.task_description`
    (`<上次会话记录 ...>` 回放块)。上轮助手说过 "下一步：加 1 写到 choice-test.md"
    —— 这是**当时的过程描述**。完成契约 `extract_expected_write_paths` 却把它
    当成本次任务"必须写出 choice-test.md"(裸相对名 → 当前工作目录没有) →
    假缺口 → 完成门把真完成判成未完成。

修法:
    `completion_contract.strip_replayed_transcript()` 在提取前摘掉
    `<上次会话记录 ...>...</上次会话记录>` 回放块。
    **`<任务接续>` 指针块必须保留** —— 它含原任务全文, 是必需文件的权威来源;
    去掉它等于把续接任务的完成门关掉 (会退化成"随便说说就算完成")。
"""
from pathlib import Path

from core.multi_agent_v2.agents.completion_contract import (
    evaluate_completion_contract,
    extract_expected_write_paths,
    extract_required_test_commands,
    strip_replayed_transcript,
)


def _prompt(abs_target: str) -> str:
    """真实形状: 用户当前输入 + 续接指针块 + 上次会话回放块。"""
    return f"""继续上次未完成的任务

<任务接续>
原任务: 把上次算出的那个数字加 1，写进 {abs_target}（只写数字）
上次退出原因: round_limit（已进行 3 轮）
</任务接续>

<上次会话记录 会话=eeee4444 条数=4>
[user] 把上次算出的那个数字加 1，写进 {abs_target}（只写数字）
[tool] [execute_shell] OK
41
[assistant] 确认算出的数字是 41。下一步：加 1 写到 choice-test.md。
</上次会话记录>"""


class TestReplayDoesNotFakeRequirements:
    def test_bare_name_inside_replay_is_not_a_required_file(self, tmp_path):
        target = str(tmp_path / "choice-test.md")
        paths = extract_expected_write_paths(_prompt(target))
        assert "choice-test.md" not in paths, (
            "回放里助手说的 '写到 choice-test.md' 是历史过程描述, 不是本次要求"
        )
        assert target in paths, "指针块里的原任务路径必须仍然生效"

    def test_test_command_inside_replay_does_not_force_tests(self):
        prompt = (
            "<上次会话记录 会话=x 条数=2>\n"
            "[assistant] 我跑过 pytest tests/ 了, 全绿。\n"
            "</上次会话记录>\n"
            "把结论写进报告。"
        )
        assert extract_required_test_commands(prompt) == [], (
            "上次会话跑过测试 ≠ 本次任务要求跑测试"
        )

    def test_strip_helper_only_removes_transcript_block(self, tmp_path):
        target = str(tmp_path / "choice-test.md")
        out = strip_replayed_transcript(_prompt(target))
        assert "<上次会话记录" not in out
        assert "41" not in out
        assert "<任务接续>" in out and target in out

    def test_pointer_block_still_enforces_missing_file(self, tmp_path):
        """不许因为"摘回放"顺手把续接任务的完成门一起关掉。"""
        target = tmp_path / "not-written-yet.md"   # 故意不创建
        verdict = evaluate_completion_contract(
            _prompt(str(target)), [], can_write=True)
        assert str(target) in verdict["required_files"]
        assert verdict["ok"] is False
        assert "not-written-yet.md" in verdict["detail"]

    def test_written_abs_path_passes_even_with_polluted_replay(self, tmp_path):
        target = tmp_path / "choice-test.md"
        target.write_text("42\n", encoding="utf-8")
        verdict = evaluate_completion_contract(
            _prompt(str(target)), [], can_write=True)
        assert verdict["ok"] is True, verdict["detail"]
        assert verdict["missing_files"] == []

    def test_plain_task_unaffected(self):
        assert extract_expected_write_paths(
            "把结果写进 notes/final.md") == ["notes/final.md"]


class TestContinuationMetaIsNotADeliverable:
    """2026-10-27 真机: 会话 id 里带中文任务词 → 被当成"必需交付物"。

    现场 (tests/v2/test_e2e_github_dataflow.py::test_c_continuation_session_completes):
        `-c` 续接块的元数据行长这样:
            会话 id: 2026-10-27_074715_去_GitHub_找流行的_AI_agent_框架_生成_M（全文: ~/.xiaolei/sessions/…json）
        完成契约的"写入意图 + 路径"规则看到 `生成` + 后面那个 `.json` 路径,
        判定"必须写出这个 json" → 假失败 `completion_contract_unmet`。

    修法: 提取前摘掉 `会话 id:` / `工作目录:` 这两行元数据；
    `原任务:` / `已产出文件:` 必须保留（必需文件的权威来源）。
    """

    def test_session_pointer_with_chinese_slug_not_required(self):
        text = (
            "把 GitHub 报告写完\n\n<任务接续> 上一次会话未完成任务 …\n"
            "会话 id: 2026-10-27_074715_去_GitHub_找流行的_AI_agent_框架_生成_M"
            "（全文: ~/.xiaolei/sessions/2026-10-27_074715_去_GitHub_找流行的_"
            "AI_agent_框架_生成_M.json）\n"
            "工作目录: ~/.xiaolei/runs/2026-10-27_074715_去_GitHub_找流行的_AI_agent_框架_生成_M"
            "（里面是原任务 / 进度笔记 / 工具流水）\n"
            "原任务: 去 GitHub 找流行的 AI agent 框架，生成 Markdown 报告\n"
            "已产出文件: reports/github_agent_report.md\n</任务接续>"
        )
        assert extract_expected_write_paths(text) == [], (
            "会话指针/工作目录是导航元数据, 不是用户要求写的文件"
        )

    def test_original_task_requirement_still_extracted(self, tmp_path):
        target = str(tmp_path / "report.md")
        text = (
            "<任务接续>\n"
            "会话 id: 2026-10-27_074715_生成_M（全文: ~/.xiaolei/sessions/x.json）\n"
            f"原任务: 把结论写进 {target}\n"
            "</任务接续>"
        )
        assert extract_expected_write_paths(text) == [target], (
            "摘元数据不能顺手把原任务的必需文件一起摘掉"
        )

    def test_plain_task_unaffected(self):
        assert extract_expected_write_paths("把结果写进 notes/final.md") == ["notes/final.md"]
