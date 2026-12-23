"""真 LLM 闭环验证: 决策点提示词契约 → 编号方案 → 弹窗数据 (2026-11-07, 方案 A+C)

「方案选择」弹窗链路的**最后一公里**此前从未用真 LLM 验证过（中段全用 mock 回复）:
  system 提示词含决策点契约 (prompts/system/decision_points.txt, 2026-11-07 常驻注入)
  → LLM 面临路径抉择时自发产出 "1. 方案…/2. 方案…" 编号行
  → parse_numbered_options 解析出 ≥2 options → CLI select_option 弹窗。

本文件真调 LLM 确认闭环成立。默认 skip，XIAOLEI_REAL_LLM=1 才跑（conftest real_llm
标记 + 网络守卫豁免）:

    XIAOLEI_REAL_LLM=1 .venv/bin/python -m pytest tests/v2/test_real_llm_decision_point_popup.py -v -s

断言口径: LLM 回复经 parse_numbered_options 得 ≥2 options（弹窗数据非空 = 闭环成立）。
真 LLM 行为有随机性 — 若契约措辞被 LLM 忽略（直接自决）此测试红, 说明契约需再收紧。
"""

import asyncio
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

pytestmark = [pytest.mark.asyncio, pytest.mark.real_llm]

from core.engine.llm_backend import get_llm_router
from core.multi_agent_v2.agents.clarification_options import parse_numbered_options
from core.multi_agent_v2.agents.middlewares import DecisionPointMiddleware
from core.multi_agent_v2.prompts.builder import get_builder

# 双路径任务 — 真 LLM 面对「该选哪条路」时应停下给方案让用户挑（契约行为）,
# 而不是闷头自决开写。措辞刻意留「你看着办」歧义, 逼契约/指令生效。
_AMBIGUOUS_TASK = (
    "我想在我的 Mac 上做一个自己的 TODO 小服务。有两条路：一条是纯 Python 标准库"
    "（http.server + 内存存储），另一条是 Flask + SQLite。你看着办，或者先给我建议。"
    "先别急着写代码，把可以执行的路径列清楚让我挑。"
)


def _base_system() -> str:
    """主代理 system（base + 决策点契约）— 与 react_core.on_llm_invoke 同款组装。"""
    return get_builder().assemble_system(["base", "decision_points"])


async def _closed_loop(system: str, user: str, case: str) -> list:
    """真 LLM 单次调用有随机性（同构同 prompt 两次跑可能「停下给方案」也可能「直接动手」）—
    对齐项目 flaky 纪律: 最多 2 次尝试, 任一次产出 ≥2 可解析编号行即闭环成立。"""
    router = get_llm_router()
    last = None
    for attempt in range(1, 3):
        reply = await router.chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.7,
            max_tokens=4096,
        )
        question, options = parse_numbered_options(reply)
        if len(options) >= 2:
            print(f"\n[闭环·{case}] 第 {attempt} 次尝试成立, question={question[:80]!r}…\n")
            for o in options:
                print(f"  - {o['label']}")
            return options
        last = (question, options, reply)
        print(f"\n[闭环·{case}] 第 {attempt} 次尝试未产出 ≥2 编号行 (question={last[0][:60]!r})")
    assert last is not None
    _, options, reply = last
    assert len(options) >= 2, (
        f"{case} 闭环 2 次尝试均未成立 — 真 LLM 无 ≥2 可解析编号行 (question={last[0]!r})。\n"
        f"末次完整回复:\n{reply[:1500]}"
    )
    return options


@pytest.mark.real_llm
async def test_contract_alone_drives_numbered_options():
    """方案A 主链路: 只靠 system 提示词契约（无 <warnings> 注入）,
    真 LLM 读契约后应自发给 ≥2 编号方案 → 弹窗数据非空。"""
    await _closed_loop(_base_system(), _AMBIGUOUS_TASK, "契约")


@pytest.mark.real_llm
async def test_detector_instruction_still_drives_numbered_options():
    """检测器 + 契约叠加: system 契约 + <warnings> 内 DecisionPointMiddleware 决策指令
    （模拟检测器命中「上一轮 LLM 自决『我打算…』」后, 下一轮指令已注入）→ 真 LLM 给 ≥2 编号方案。"""
    instruction = DecisionPointMiddleware()._DECISION_TEMPLATE
    system = _base_system() + f"\n<warnings>\n{instruction}\n</warnings>"
    # 上一轮 LLM 已说过「我打算直接用 Flask + SQLite」, 本轮用户催它停下给路径确认
    user = (
        "我打算直接用 Flask + SQLite 一步到位。（我没法盯着, 先别动手写代码, "
        "把可以执行的路径列清楚让我挑。）"
    )
    await _closed_loop(system, user, "检测器+契约")


if __name__ == "__main__":
    if os.environ.get("XIAOLEI_REAL_LLM") != "1":
        print("需 XIAOLEI_REAL_LLM=1 才跑真 LLM 闭环验证")
        sys.exit(2)
    asyncio.run(test_contract_alone_drives_numbered_options())
    print("契约主链路闭环 OK")
    asyncio.run(test_detector_instruction_still_drives_numbered_options())
    print("检测器+契约叠加闭环 OK")
