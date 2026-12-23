"""回归守卫: 验证器证据门「群聊对话口径」豁免（P2⑥, 2026-11-01）。

## 现场

唤醒门修复（66842a94）后，群聊唤醒任务不再被产出型分类误判；但残余二杀：
群聊口径回复里 LLM 自述「已验证 / 我核过算法」仍触发
`react_core._verification_evidence_gate` 的「声称已验证但未贴输出」追问
（hard 催 3 次 → `exit_reason=verification_claim_unbacked`，聊天回复被判失败）。
对话里的「验证」多指「我核过推理」，不是跑验证器 —— 此追问在群聊口径是误伤。

## 本文件钉住的行为

1. 群聊唤醒任务（WAKE_TASK_MARK 拼接体）+ 剥壳后群消息正文**非产出型**
   → 自述「验证通过」放行（不催证据、不打 verification_claim_unbacked）；
2. 同话术出现在**产出型**任务 → 照拦（hard 门不变）—— 含两个口径：
   a) 群唤醒但正文要产出物（"写个脚本并验证"）；
   b) 非群唤醒的普通任务；
3. 豁免路径 `_verification_unverified_claim` 标记照打留痕；
4. 判定必须走既有单一来源（WAKE_TASK_MARK + 零交付门同源的产出型判定），
   拼接体里的脚手架（账本/硬约束块的"落盘/交付/文件"词）不许冒充任务要求。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import _postcondition_gate  # noqa: E402
from core.group.delivery import WAKE_TASK_MARK  # noqa: E402


def _wake_task(group_msg: str) -> str:
    """仿 delivery.build_wake_task 拼接体（群消息块 + 账本脚手架 + 硬约束脚手架）。

    脚手架里故意带产出型词（落盘/交付/文件）—— 分类只看剥壳后的群消息正文。
    """
    return (
        f"{WAKE_TASK_MARK}\n"
        f"群「测试群」(gid=g-e2e) 里有人把这件事派给了你（会话 s-1）：\n\n"
        f"{group_msg}\n\n"
        "## 本会话账本上下文（最近 8 条）\n"
        "- [assistant] 最近完成的工作是数据整理，交付与验证（产物位于 …/目录文件清单.md）\n\n"
        "## 硬约束（不从头重做）\n"
        "1. 先读账本上下文；2. 把结论写在正文里；3. 需要的产物落盘"
    )


# 非产出型群消息正文（不命中 _PRODUCTION_KEYWORDS）
_CHAT_MSG = "一句话回答：今天该群聊里还缺什么信息？"
# 产出型群消息正文（写/脚本/验证 全命中）
_PROD_MSG = "写一个 todo 脚本，落盘后跑一遍并验证行为"
# 自述「已验证」话术（命中 claims_suite_verification 的「验证通过」）
_CLAIM_ANSWER = "我复核过一遍推理，验证通过，没问题。"


def _ctx(task_description: str):
    c = RunContext(task_description=task_description)
    c.tool_results = []
    c.final_answer = _CLAIM_ANSWER
    c._agent_declared_complete = True
    return c


# ── 1. 群聊唤醒 + 非产出型正文 + 自述「已验证」→ 放行 ─────────────


def test_group_chat_wake_unbacked_claim_passes():
    ctx = _ctx(_wake_task(_CHAT_MSG))
    blocked, reason = _postcondition_gate(ctx)
    assert not blocked, f"群聊口径「已验证」声称应豁免证据门: {reason}"
    # 不拦时 reason 允许带非拦截标签（如 "non_production"），只锁死验证类驳回码
    assert reason not in ("verification_claim_unbacked", "verification_failed",
                          "verification_stale"), reason
    assert not getattr(ctx, "forced_instructions", ""), "豁免后不许再注入催证据指令"
    assert not getattr(ctx, "interrupted", False)
    assert getattr(ctx, "exit_reason", "") != "verification_claim_unbacked"


# ── 2. 同话术在产出型任务 → 照拦（hard 门不变）────────────────────


def test_group_wake_production_body_still_blocked():
    """群唤醒但正文要产出物（写脚本并验证）→ 不豁免，照催证据。"""
    ctx = _ctx(_wake_task(_PROD_MSG))
    blocked, reason = _postcondition_gate(ctx)
    assert blocked, "产出型群唤醒任务必须照拦"
    assert reason == "verification_claim_unbacked", reason
    assert getattr(ctx, "forced_instructions", ""), "必须注入催证据的纠正指令"
    assert not getattr(ctx, "interrupted", False), "第一次是纠正, 不是判死"


def test_plain_task_same_claim_still_blocked():
    """非群唤醒的普通任务同话术 → 不豁免（豁免只认 WAKE_TASK_MARK 单一来源）。"""
    ctx = _ctx(_CHAT_MSG)
    blocked, reason = _postcondition_gate(ctx)
    assert blocked, "非群聊任务必须照拦"
    assert reason == "verification_claim_unbacked", reason


# ── 3. 豁免路径标记留痕 ──────────────────────────────────────────


def test_exempt_path_stamps_marker():
    ctx = _ctx(_wake_task(_CHAT_MSG))
    _postcondition_gate(ctx)
    assert getattr(ctx, "_verification_unverified_claim", False) is True, \
        "豁免放行也必须打 _verification_unverified_claim 标记留痕"


# ── 4. 脚手架词不许冒充任务要求（分类只看剥壳后的群消息正文）─────


def test_scaffold_keywords_do_not_flip_caliber():
    """_wake_task 拼接体里账本/硬约束块带「落盘/交付/文件」词 ——
    剥壳后正文非产出型时不得被脚手架词翻成产出型（否则豁免被旁路）。"""
    ctx = _ctx(_wake_task(_CHAT_MSG))
    blocked, _reason = _postcondition_gate(ctx)
    assert not blocked, "脚手架词命中不许把群聊口径误判成产出型"


def test_exempt_gate_does_not_reparse_scaffold_only():
    """反向对照：正文与脚手架都不含声称短语 → 无 issue，直接放行（不误打标记）。"""
    ctx = _ctx(_wake_task(_CHAT_MSG))
    ctx.final_answer = "还缺今天的数据，明天补。"
    blocked, reason = _postcondition_gate(ctx)
    assert not blocked, f"无声称短语不应有任何拦截: {reason}"
    assert not getattr(ctx, "_verification_unverified_claim", False)
