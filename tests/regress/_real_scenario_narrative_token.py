"""真实场景小例子：叙述型证据句不再被当成规格项（2026-12-05 修复验证）。

复现 07:13 那次续接任务：任务书把"上次失败原因/工具输出"用反引号拼进来，
旧版反引号规则会把这些证据句切成功能 token，逼 agent 在报告里逐字复现
才能过 spec_reconcile —— 于是 agent 只能改报告措辞，而不是做实事。

本例子走真实函数链路（build_spec_snapshot → spec_reconcile），不依赖 LLM。
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import build_spec_snapshot, spec_reconcile


# 续接任务书：1 个真功能项 + 4 个叙述型证据碎片（反引号包裹）
TASK = (
    "验证未通过（3 次催改后仍红），请继续修复。上次失败原因：尚未运行任务要求的测试。\n"
    "`下执行`、`结果为 **164/164 通过、0 失败**（`、`已在交付报告`、`grep` 核对。\n"
    "补齐 `activity.review`、`activity.pin`，支持 --dry。"
)

# agent 的真实交付：补了文件、报告写自然语言，没有逐字复现那些证据句
DELIVERABLE = (
    "已补齐 activity.review 与 activity.pin，新增 --dry 选项。\n"
    "验证：python3 -m pytest 全部通过；路由评测 164/164，0 失败。"
)


def main():
    print("=" * 68)
    print("真实场景小例子：续接任务书里的叙述证据句不再卡住完成门")
    print("=" * 68)

    # 1) 冻结规格
    snap = build_spec_snapshot(TASK)
    print(f"\n[1] 冻结后的规格 items：{snap['items']}")
    assert "activity.review" in snap["items"]
    assert "activity.pin" in snap["items"]
    assert "--dry" in snap["items"]
    for noise in ("下执行", "结果为 **164/164 通过、0 失败**（", "已在交付报告", "grep"):
        assert noise not in snap["items"], f"叙述碎片不该进规格：{noise}"
    print("    ✅ 4 个叙述碎片被滤掉，3 个真功能项保留")

    # 2) 用真实交付物过 spec_reconcile
    rep = spec_reconcile(snap, DELIVERABLE)
    print(f"\n[2] spec_reconcile 判定：verdict={rep['verdict']}")
    print(f"    implemented={rep['implemented']}")
    print(f"    missing={rep['missing_in_deliverable']}")
    assert rep["verdict"] == "PASS", f"真功能项都落地了，应 PASS，got {rep}"
    print("    ✅ 报告没逐字复现证据句，也顺利通过（不再逼 agent 改措辞）")

    # 3) 对照：旧规则下同样的交付物会被判 FAIL
    old_items = snap["items"] + ["grep", "下执行", "结果为 **164/164 通过、0 失败**（", "已在交付报告"]
    dtext = DELIVERABLE.lower()
    old_missing = [it for it in old_items if it.lower() not in dtext]
    print(f"\n[3] 对照（旧规则，叙述项当规格）：missing={old_missing}")
    assert old_missing, "旧规则下这些叙述句没逐字复现，必然 missing → FAIL"
    print("    ✅ 印证：旧规则正是因为要求逐字复现证据句才误判")

    # 4) 反向守卫：真没做功能时仍要 FAIL
    rep_empty = spec_reconcile(snap, "啥也没做")
    print(f"\n[4] 反向守卫：空交付 verdict={rep_empty['verdict']}")
    assert rep_empty["verdict"] == "FAIL"
    print("    ✅ 真缺功能仍被拦截，门没有失效")

    print("\n" + "=" * 68)
    print("🎉 小例子通过：修复后 agent 做实事即可过门，不再被叙述句逼去改报告")
    print("=" * 68)


if __name__ == "__main__":
    main()
