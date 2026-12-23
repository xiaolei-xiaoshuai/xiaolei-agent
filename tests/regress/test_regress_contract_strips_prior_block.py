"""回归: 切会话/追问的「旧任务脚手架块」不许泄漏进完成契约（Part B，2026-11-20）

## 现场（会话 30a3f407，2026-11-20）

用户 `/switch` 切进一个旧会话（之前跑过「写 /tmp/real_fail_demo/verify.sh 并运行」，
烂尾），然后问「一加一等于几」。`chat_handler` 用
`_task_description_with_prior(request, prior)` 把 **旧 `<之前的对话>` +
旧 `<上次已经做过的探查>` + 新问题** 拼成一个 compound `Task.description`：

    <之前的对话> ... 写 /tmp/real_fail_demo/verify.sh 并运行 ... </之前的对话>
    <上次已经做过的探查> write_file/execute_shell 流水 ... </上次已经做过的探查>
    <当前任务>
    一加一等于几？
    </当前任务>
    （以上 <当前任务> 才是本次要执行的事；...）

完成契约门抽「必需文件/测试」时走 `_classification_task` → `strip_agent_scaffold`。
旧实现只剥 `<上次会话记录>`（`-c` 回放块），**没剥** `<之前的对话>` /
`<上次已经做过的探查>`，也没拆 `<当前任务>` 壳 → 旧任务那行「写 verify.sh … 运行
bash verify.sh」被当成**新问题**的必需文件/测试 → 3 次催改用尽 → 收尾挂「契约
未满足，是否继续」弹窗 → 用户「继续」→ 带着旧任务续跑（「答完一加一又去跑
verify.sh」的完整链路）。

修法（`completion_contract.strip_prior_conversation_block`，接进 `strip_agent_scaffold`
最外层）：
- 有 `<当前任务>` 块 → 只取**块内内容**（旧历史块 + 尾部提示全丢）= 本次真实请求；
- 无 `<当前任务>` 块（纯文本 / 子代理 / argv / `-c` 续接）→ 剥掉两块旧脚手架，
  保留其余正文（含 `<任务接续>` 原任务权威源）。

与 goal_store._strip_scaffold_blocks 同口径（C11 全量给人翻账本、判定只作用模型要求）。
"""
from core.multi_agent_v2.agents.completion_contract import (
    extract_expected_write_paths,
    extract_required_test_commands,
    strip_agent_scaffold,
    strip_prior_conversation_block,
)

# 现场 compound（_task_description_with_prior 的真实拼接结构，逐字仿形）
_COMPOUND = (
    "\n\n<之前的对话>\n"
    "user: 帮我在 /tmp/real_fail_demo 写一个 verify.sh 并运行 bash verify.sh\n"
    "assistant: 已生成 verify.sh，运行中…\n"
    "</之前的对话>\n"
    "（这是同一个会话里之前说过的话, **不是当前任务**；当前任务以消息末尾的 "
    "<当前任务> 为准。）\n\n"
    "<上次已经做过的探查>\n"
    "write_file: /tmp/real_fail_demo/verify.sh\n"
    "execute_shell: bash /tmp/real_fail_demo/verify.sh\n"
    "</上次已经做过的探查>\n\n"
    "<当前任务>\n"
    "一加一等于几？\n"
    "</当前任务>\n"
    "（以上 <当前任务> 才是本次要执行的事；<之前的对话> 只用于理解指代。）"
)


# ── 剥壳口径 ─────────────────────────────────────────────

def test_unwrap_current_task_drops_prior_blocks():
    """有 <当前任务> → 只留块内内容，旧脚手架全丢。"""
    stripped = strip_agent_scaffold(_COMPOUND)
    assert "一加一等于几" in stripped
    assert "verify.sh" not in stripped
    assert "之前的对话" not in stripped
    assert "上次已经做过的探查" not in stripped
    assert "write_file" not in stripped


def test_bare_text_strips_prior_blocks_keeps_rest():
    """无 <当前任务>（纯文本）→ 剥两块旧脚手架，保留其余正文。"""
    text = (
        "<之前的对话>\n"
        "user: 写 /tmp/real_fail_demo/verify.sh 并运行\n"
        "</之前的对话>\n"
        "<上次已经做过的探查>\n"
        "execute_shell: bash verify.sh\n"
        "</上次已经做过的探查>\n"
        "请在 ~/Desktop/probe6/own.py 创建 md5 封装。"
    )
    stripped = strip_prior_conversation_block(text)
    assert "verify.sh" not in stripped
    assert "own.py" in stripped


# ── 契约提取口径（Point 2 症状）──────────────────────────

def test_old_task_required_file_no_longer_leaks():
    """新问题「一加一等于几」的契约不许再含旧任务的 verify.sh。"""
    assert not any("verify.sh" in p for p in extract_expected_write_paths(_COMPOUND))


def test_old_task_required_test_no_longer_leaks():
    assert not any(
        ("verify.sh" in c or "bash" in c.lower())
        for c in extract_required_test_commands(_COMPOUND)
    )


def test_plain_question_has_no_contract_requirements():
    """纯问答既无必需文件也无必需测试 → 收尾不会因契约挂弹窗。"""
    assert extract_expected_write_paths(_COMPOUND) == []
    assert extract_required_test_commands(_COMPOUND) == []


def test_standalone_task_with_own_write_intent_still_extracted():
    """正面对照：没走 compound 的独立任务，自己的写意图仍要抽到（未误剥）。"""
    task = "请在 ~/Desktop/probe7/own.py 创建一个 md5 封装脚本，含 __main__ 自测。"
    assert any("own.py" in p for p in extract_expected_write_paths(task))


def test_current_task_with_own_write_intent_still_extracted():
    """compound 里当前任务本身带写意图 → 仍要抽到自己的文件（壳拆开不影响正文）。"""
    compound = (
        "<之前的对话>\nuser: 旧事\n</之前的对话>\n"
        "<当前任务>\n"
        "请在 ~/Desktop/probe8/cur.py 创建排序脚本。\n"
        "</当前任务>\n（尾部提示）"
    )
    assert any("cur.py" in p for p in extract_expected_write_paths(compound))
    # 旧脚手架里的东西不许串进来
    assert not any("real_fail_demo" in p for p in extract_expected_write_paths(compound))


# ── 2026-12-05 session 51849de0: 带括号后缀的折叠标签 ──────
# system 实际注入的是 `<之前的对话（已折叠，旧任务降级为事实描述）>`，
# 不是精确的 `<之前的对话>`。旧正则匹配数=0 → 折叠块泄漏 → turn_summary 里的
# 「已改文件 / 未完成 todo」路径被当成必需文件 → 6 个假缺口（含不存在的
# router_cases.js）→ 契约 3 次催改 +「继续修/收手」弹窗 + 续接重开 = 死循环。
_FOLDED_LABEL_COMPOUND = (
    "\n\n<之前的对话（已折叠，旧任务降级为事实描述）>\n"
    "# 本回合摘要（turn_summary）\n"
    "- 进度: 0/6 · 未完成: 补 evals/router_cases.js / 写 tests/test_x\n"
    "- 已改文件: agent-service/app/routing/router.py, "
    "agent-service/app/graph/main_agent.py, app/tools/registry.py\n"
    "</之前的对话（已折叠，旧任务降级为事实描述）>\n"
    "<摘要点之后的新消息>\n"
    "你: 那就把没完成的继续执行了吧。\n"
    "</摘要点之后的新消息>\n"
    "<当前任务>\n"
    "那就把没完成的继续执行了吧。\n"
    "</当前任务>\n"
)


def test_folded_label_prior_block_stripped():
    """带括号后缀的折叠块必须被剥掉，不能让历史路径泄漏。"""
    stripped = strip_agent_scaffold(_FOLDED_LABEL_COMPOUND)
    assert "router_cases.js" not in stripped
    assert "main_agent.py" not in stripped
    assert "registry.py" not in stripped
    assert "那就把没完成的继续执行了吧" in stripped


def test_folded_label_no_false_required_files():
    """回归核心: 折叠块里的历史路径不再被误判为本次必需文件。"""
    files = extract_expected_write_paths(_FOLDED_LABEL_COMPOUND)
    assert files == [], f"历史块路径泄漏成必需文件: {files}"


def test_folded_label_no_false_required_tests():
    assert extract_required_test_commands(_FOLDED_LABEL_COMPOUND) == []


def test_bare_folded_label_without_current_task_stripped():
    """无 <当前任务> 时（续接/argv）带括号折叠块也要剥掉。"""
    text = (
        "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "user: 写 /tmp/old/verify.sh 并运行\n"
        "</之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "请创建 ~/Desktop/new/own.py。"
    )
    stripped = strip_prior_conversation_block(text)
    assert "verify.sh" not in stripped
    assert "own.py" in stripped
    assert not any("verify.sh" in p for p in extract_expected_write_paths(text))


def test_summary_point_tail_block_stripped():
    """`<摘要点之后的新消息>` 是 turn_summary 脚手架，路径不许泄漏成必需文件。"""
    text = (
        "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "- 已改文件: agent-service/app/graph/main_agent.py\n"
        "</之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "<摘要点之后的新消息>\n"
        "你: 补 evals/router_cases.json\n"
        "</摘要点之后的新消息>\n"
        "请创建 ~/Desktop/new/own.py。"
    )
    stripped = strip_prior_conversation_block(text)
    assert "router_cases.json" not in stripped
    assert "main_agent.py" not in stripped
    assert "own.py" in stripped
    files = extract_expected_write_paths(text)
    assert files == ["/Users/Admin/Desktop/new/own.py"], files
