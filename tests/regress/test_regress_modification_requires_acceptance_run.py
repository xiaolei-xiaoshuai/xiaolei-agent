"""回归守卫: 修改类任务收工前必须真跑项目验收 (2026-10-24 基准实跑)。

## 现场 (session 1b47417c, OpenMausBot 会话回放题)

agent 改完 `replay.mjs` 后只跑了自测:

    node --random-seed=0     replay.mjs
    node --random-seed=99999 replay.mjs
    cmp reportA reportB

真正的 11 项 verifier 一次没跑, 收尾答复却写 "All checks pass."。
外部 verifier 实跑 **9/11** (compacted_len / compacted_subset_valid FAIL)。

## 根因

系统提示词只有"产出纪律"(够用就产出), 没有"验收纪律"(改完必须真跑验收)。
模型把"自测通过"当成了"验收通过"。

## 修法 (本文件钉住的行为)

1. `prompts/system/base.txt` 新增「验收纪律」硬约束, 随主代理 system prompt 每轮注入:
   - 动过文件 → 收工前 MUST 跑项目自带验收入口 (verify.sh / pytest / npm test / make test);
   - 自测/import 检查 ≠ 验收;
   - 完成依据是验收器真实输出, 且 MUST 晚于最后一次改文件;
   - 没有入口或验收失败 → 如实说, 禁止无证据地说 "All checks pass" / "验证通过"。
2. `prompts/tools/update_goal.txt` 在"声明完成"的工具描述里同步这条约束。
3. 提示词不是"建议": 真正兜底的仍是 verify_claim 证据门 (见
   test_regress_verifier_failed_blocks_complete.py); 本文件只保证约束被写进提示词。
"""

import os

from core.multi_agent_v2.prompts.builder import PromptBuilder

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROMPTS_ROOT = os.path.join(REPO_ROOT, "prompts")


def _read(rel: str) -> str:
    with open(os.path.join(REPO_ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestAcceptanceDisciplineInSystemPrompt:
    def test_base_txt_has_acceptance_discipline_section(self):
        txt = _read("prompts/system/base.txt")
        assert "验收纪律" in txt, "base.txt 缺「验收纪律」段落"

    def test_acceptance_section_is_loaded_into_main_system_prompt(self):
        """主代理 system prompt = assemble_system(['base']) — 段落必须真的在里面。"""
        builder = PromptBuilder(root_dir=os.path.join(REPO_ROOT, "prompts"))
        system = builder.assemble_system(["base"])
        assert "验收纪律" in system
        assert "自测 ≠ 验收" in system

    def test_must_run_real_verifier_after_editing(self):
        txt = _read("prompts/system/base.txt")
        for entry in ("verify.sh", "pytest", "npm test", "make test"):
            assert entry in txt, f"验收入口示例缺 {entry}"
        assert "MUST 真跑一次项目验收" in txt
        assert "MUST 晚于最后一次改文件" in txt

    def test_self_test_is_not_acceptance(self):
        txt = _read("prompts/system/base.txt")
        assert "自测 ≠ 验收" in txt
        assert "冒烟" in txt
        assert "All checks pass" in txt, "必须点名禁止这句无证据措辞"

    def test_no_acceptance_entry_or_failure_must_be_admitted(self):
        txt = _read("prompts/system/base.txt")
        assert "没有可用验收命令" in txt
        assert "验收未通过" in txt

    def test_forbids_weakening_verifier(self):
        txt = _read("prompts/system/base.txt")
        assert "不许为了让验收变绿去改验收器或期望值" in txt

    def test_update_goal_tool_description_requires_post_edit_acceptance_run(self):
        txt = _read("prompts/tools/update_goal.txt")
        assert "AFTER the last file change" in txt
        assert "Self-tests or import checks do not count" in txt
        assert "all checks pass" in txt.lower()
