"""回归守卫: P0-3 零交付物门「群聊唤醒」豁免（P2⑦, 2026-11-02 用户拍板缺陷B）。

## 现场

2026-11-01/02 8001 群 E2E：relay 接力任务正文含「还有哪里可以再**改**」，
`react_core._PRODUCTION_KEYWORDS` 裸「改」字把群聊讨论误分类为产出型 →
P0-3 门（`P0-3 guard: production task without deliverable, forcing
continuation`）逼续轮，LLM 实际已按群聊口径完成（update_goal reason：
"未写文件是遵循约束而非未完成"），回复正文质量正常却被扣
「⚠️ 未完成：子代理未返回有效结果 / ⚠️ 未通过完成门」前缀。

## 本文件钉住的行为

1. P0-3 产出型标记 `_p03_production_flag`：关键词命中但任务来自群聊唤醒
   （WAKE_TASK_MARK 拼接体）→ False（豁免）；群唤醒脚手架块已声明
   「不要写文件落盘 —— 回复正文就是交付物（系统直接放行）」；
2. 普通（非群唤醒）任务关键词命中 → True，门照旧（豁免只认唤醒标记，
   不重解析正文措辞）；
3. `_is_group_wake_task` 纯标记判定：raw task / _goal_anchor 含
   WAKE_TASK_MARK 即真，不含即假（脚手架词不参与）；
4. P2⑥ `_is_group_chat_caliber` 语义不漂移（重构复用标记判定后照旧：
   群唤醒+非产出 → 真；群唤醒+产出 → 假；普通+非产出 → 假）。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents import react_core  # noqa: E402
from core.group.delivery import WAKE_TASK_MARK  # noqa: E402

# ── 拼接体脚手架（脚手架里故意带产出型词，判定不许被它带跑） ──────────


def _wake_task(group_msg: str) -> str:
    return (
        f"{WAKE_TASK_MARK}\n"
        f"群「测试群」(gid=g-e2e) 里有人把这件事派给了你（会话 s-1）：\n\n"
        f"{group_msg}\n\n"
        "## 本会话账本上下文（最近 8 条）\n"
        "- [assistant] 最近完成的工作是数据整理，交付与验证（产物位于 …/目录文件清单.md）\n\n"
        "## 硬约束（不从头重做）\n"
        "1. 先读账本上下文；2. 把结论写在正文里；3. 需要的产物落盘"
    )


# 讨论型群消息正文（「改」字裸命中 _PRODUCTION_KEYWORDS，现场缺陷B 同款）
_DISCUSS_MSG = "接着讨论：list 命令的设计还有哪里可以再改？说说你的想法"
# 讨论型群消息正文（无产出型词）
_CHAT_MSG = "一句话回答：今天该群聊里还缺什么信息？"
# 产出型群消息正文（写/脚本/验证 全命中）
_PROD_MSG = "写一个 todo 脚本，落盘后跑一遍并验证行为"
# 普通任务（非群唤醒），产出型词命中
_PLAIN_PROD_TASK = "把部署脚本改完并写一份报告"


def _ctx(task_description: str, anchor: str = ""):
    c = RunContext(task_description=task_description)
    c.tool_results = []
    if anchor:
        c._goal_anchor = anchor
    return c


# ── 1. P0-3 门：群聊讨论任务豁免（缺陷B 现场） ───────────────────────


def test_p03_flag_group_wake_discussion_exempt():
    """「再改」讨论体群唤醒 → P0-3 产出型标记 False（不再逼续轮）。"""
    ctx = _ctx(_wake_task(_DISCUSS_MSG))
    assert react_core._p03_production_flag(ctx) is False, (
        "群聊讨论正文的裸「改」字不该让 P0-3 零交付物门逼续轮（缺陷B 现场）"
    )


def test_p03_flag_plain_task_kept():
    """普通任务关键词命中 → P0-3 照旧拦（豁免只认群唤醒标记）。"""
    ctx = _ctx(_PLAIN_PROD_TASK)
    assert react_core._p03_production_flag(ctx) is True


def test_p03_flag_group_wake_plain_false_too():
    """群唤醒无关键词正文 → 本来就 False，行为不变。"""
    ctx = _ctx(_wake_task(_CHAT_MSG))
    assert react_core._p03_production_flag(ctx) is False


def test_p03_flag_anchor_group_wake_exempt():
    """唤醒标记只在 _goal_anchor（原任务）里也算群唤醒。"""
    ctx = _ctx("（拼接体已剥壳）接着讨论设计，还有哪里可以再改？",
               anchor=_wake_task(_DISCUSS_MSG))
    assert react_core._p03_production_flag(ctx) is False


# ── 2. _is_group_wake_task：纯标记判定 ─────────────────────────────


def test_group_wake_marker_present():
    assert react_core._is_group_wake_task(_ctx(_wake_task(_CHAT_MSG))) is True


def test_group_wake_marker_absent():
    assert react_core._is_group_wake_task(_ctx(_PLAIN_PROD_TASK)) is False


def test_group_wake_scaffold_words_do_not_trigger():
    """只有脚手架词（落盘/文件）、没有唤醒标记 → 不算群唤醒。"""
    ctx = _ctx("整理一下这批数据，需要的产物落盘成文件")
    assert WAKE_TASK_MARK not in ctx.task_description
    assert react_core._is_group_wake_task(ctx) is False


# ── 3. P2⑥ _is_group_chat_caliber 语义不漂移 ──────────────────────


def test_caliber_group_wake_non_production_true():
    ctx = _ctx(_wake_task(_CHAT_MSG))
    assert react_core._is_group_chat_caliber(ctx) is True


def test_caliber_group_wake_production_false():
    """群唤醒但正文要产物 → 非群聊对话口径（P2⑥ 硬门不变）。"""
    ctx = _ctx(_wake_task(_PROD_MSG))
    assert react_core._is_group_chat_caliber(ctx) is False


def test_caliber_plain_non_production_false():
    ctx = _ctx("帮我看看这段日志有没有异常")
    assert react_core._is_group_chat_caliber(ctx) is False
