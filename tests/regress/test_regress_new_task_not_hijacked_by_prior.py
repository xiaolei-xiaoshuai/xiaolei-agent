"""回归: 新任务不能被旧会话的"未完成断点"劫持。

2026-10-22 dive 真机 (`9c67867c`):
  · 会话里已经聊过 deerflow; 用户发新任务"分析 dive-into-llms 的 11 章"。
  · `description = request + _prior` 把 `<之前的对话>` 放在**最后** (位置更显著),
    模型第一句就是"我已经派子代理分析 deerflow…现在补跑 echo hello && date",
    然后才去 dive 目录 —— 旧任务被当成了当前任务。
  · 同一轮若带 `-c`, CLI 调 `build_continuation_context()` 不传 task_hint,
    永远取全局最新断点 (deerflow 的 middleware_kill), 又给新任务挂上旧续接块。

修法:
  1) `_task_description_with_prior`: 历史在前, 当前任务在后并包进 `<当前任务>`;
     明说历史里的旧项目/旧补跑与当前任务无关。
  2) `resolve_cli_continuation`: 有 task 时只接**同一件事**的断点; 匹配不上
     按新任务执行, 绝不拿别人的断点顶上。
"""
import json
from pathlib import Path

import pytest

from cli.handlers import chat_handler as ch
from core.memory import conversation_ledger as _cl_mod
from core.memory import task_continuation as tc


@pytest.fixture(autouse=True)
def _hermetic_ledger(tmp_path, monkeypatch):
    """C10 翻转后 list_unfinished ① 源读账本（HISTORY_ROOT）+ runs/（XIAOLEI_STATE_DIR）。

    旧测试只 monkeypatch `_goals_dir`，账本侧没 patch → 生产 ~/.xiaolei/history
    被 ① 源捞进清单，`TestSessionTranscriptReplay` / `test_cli_continue_without_task_keeps_global_latest`
    断言失败。
    """
    monkeypatch.setattr(_cl_mod, "HISTORY_ROOT", tmp_path / "history")


TASK_DEERFLOW = "'/Volumes/应用及项目扩展/deerflow' 分析这个项目"
TASK_DIVE = "分析 /Volumes/应用及项目扩展/dive-into-llms 的 11 章"


def _write_goal(goals_dir: Path, saved_at: str, task: str,
                exit_reason: str = "middleware_kill_plan") -> None:
    goals_dir.mkdir(parents=True, exist_ok=True)
    g = {
        "task": task, "exit_reason": exit_reason,
        "rounds_done": 2, "max_rounds": 10, "saved_at": saved_at,
        "files_written": [], "progress_note": "已读 12 个文件",
    }
    p = goals_dir / f"{abs(hash(task)) % 10**16:016x}.json"
    p.write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")


def _seed(tmp_path, monkeypatch):
    goals = tmp_path / "goals"
    # deerflow 更新 = 旧行为"全局最新"会选它
    _write_goal(goals, "2026-10-22T19:14:22", TASK_DIVE)
    _write_goal(goals, "2026-10-22T20:00:00", TASK_DEERFLOW)
    monkeypatch.setattr(tc, "_goals_dir", lambda: goals)
    return goals


def _cli(history):
    return type("Cli", (), {
        "session_id": "9c67867c",
        "user_id": "u",
        "chat_history": list(history),
    })()


# ── 1) `<之前的对话>` 不是当前任务 ──────────────────────────────────────

def test_prior_block_says_it_is_not_current_task():
    prior = ch._prior_conversation_block(
        _cli([
            {"role": "user", "content": "分析 deerflow 项目"},
            {"role": "assistant", "content": "已派子代理分析 deerflow。"},
        ]),
        "继续",
    )
    assert "<之前的对话>" in prior
    assert "不是当前任务" in prior, "必须明说历史不是当前任务"
    assert "新项目/新目录" in prior or "新项目" in prior, (
        "必须覆盖'历史提过别的项目'这种情况"
    )


def test_new_target_path_omits_old_history():
    """新目录/新项目 → 旧历史整段省略, 不能把 deerflow 带进 dive 的 prompt。"""
    prior = ch._prior_conversation_block(
        _cli([
            {"role": "user", "content": "分析 deerflow 项目"},
            {"role": "assistant", "content": "已派子代理分析 deerflow, 产出 HTML 报告。"},
        ]),
        TASK_DIVE,
    )
    assert "deerflow" not in prior, f"新任务仍带着旧项目历史: {prior!r}"
    assert "新目录/新项目" in prior or "新项目" in prior
    assert "已省略" in prior


def test_followup_same_project_keeps_history():
    """同一项目的追问 (路径在历史里出现过) 仍要带历史, 不能误伤。"""
    same_project = "分析 /Volumes/应用及项目扩展/deerflow 的第 2 章"
    prior = ch._prior_conversation_block(
        _cli([
            {"role": "user", "content": "分析 /Volumes/应用及项目扩展/deerflow 项目"},
            {"role": "assistant", "content": "已派子代理分析 deerflow。"},
        ]),
        same_project,
    )
    assert "<之前的对话>" in prior
    assert "deerflow" in prior
    assert "已省略" not in prior


def test_question_and_continue_keep_history():
    hist = [
        {"role": "user", "content": "分析 deerflow 项目"},
        {"role": "assistant", "content": "已派子代理分析 deerflow。"},
    ]
    q = ch._prior_conversation_block(_cli(hist), "你上次交付了什么？")
    c = ch._prior_conversation_block(_cli(hist), "继续")
    assert "deerflow" in q and "<之前的对话>" in q
    assert "deerflow" in c and "<之前的对话>" in c


def test_current_task_is_wrapped_and_placed_after_history():
    prior = ch._prior_conversation_block(
        _cli([
            {"role": "user", "content": "分析 deerflow 项目"},
            {"role": "assistant", "content": "已派子代理分析 deerflow。"},
        ]),
        "继续",
    )
    desc = ch._task_description_with_prior(TASK_DIVE, prior)

    assert desc.index("<之前的对话>") < desc.index("<当前任务>"), (
        "当前任务必须在历史之后, 不能被历史压住"
    )
    assert desc.index(TASK_DIVE) > desc.index("<当前任务>")
    assert "忽略历史里的旧目标和旧补跑" in desc, (
        "必须给模型一条明确的'旧任务不是当前任务'的指令"
    )
    # 历史正文仍在 (追问/指代还要用)
    assert "deerflow" in desc


def test_no_prior_keeps_request_verbatim():
    assert ch._task_description_with_prior("分析 dive", "") == "分析 dive"


# ── 2) `-c [task]` 只接同一件事的断点 ──────────────────────────────────

def test_cli_continue_matches_same_task_only(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)

    cmd, found = tc.resolve_cli_continuation(TASK_DIVE.split())

    assert found is True
    assert "<任务接续>" in cmd
    assert "dive-into-llms" in cmd
    assert "deerflow" not in cmd, "新任务拿到了别的项目的断点"


def test_cli_continue_no_match_runs_as_new_task(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)

    new_task = "帮我写个贪吃蛇游戏"
    cmd, found = tc.resolve_cli_continuation(new_task.split())

    assert found is False
    assert "<任务接续>" not in cmd
    assert cmd == new_task, "匹配不上时应按新任务原文执行, 不能挂别人的断点"


def test_cli_continue_without_task_keeps_global_latest(tmp_path, monkeypatch):
    """`xiaolei -c` 不带任务: 仍然接得上 (2026-10-26 按用户拍板迁移语义)。

    旧: 无 task → 直接取"全局最新"(这里是 deerflow), 用户没得选。
    新: 桌上同时有好几件没干完的活儿时, **先列菜单让用户选哪个**; 只有一个才自动接。
    本守卫同时锁住三半, 保证 `-c` 不带参这个主用法没坏:
      · 多个 + 无 chooser → found=False (不闷头挑, 由 CLI 打印菜单);
      · 多个 + 用户选了 deerflow → 接的就是它;
      · 只剩 1 个 → 自动接, 不烦用户。
    """
    import json as _json

    _seed(tmp_path, monkeypatch)

    cmd, found = tc.resolve_cli_continuation([])
    assert found is False and "<任务接续>" not in cmd, "多个未完成时不许替用户猜"
    assert tc.needs_choice([]) is True

    goals = tc.list_unfinished()
    deer = [g for g in goals if "deerflow" in str(g.get("task", ""))]
    assert deer, "种子应含 deerflow 那条"
    cmd, found = tc.resolve_cli_continuation([], chooser=lambda gs: deer[0])
    assert found is True and "<任务接续>" in cmd and "deerflow" in cmd

    for f in list((tmp_path / "goals").glob("*.json")):
        if "deerflow" not in str(_json.loads(f.read_text(encoding="utf-8")).get("task", "")):
            f.unlink()
    cmd, found = tc.resolve_cli_continuation([])
    assert found is True and "deerflow" in cmd, "只剩一个时应自动接上"


# ── 3) CLI 接线守卫 (非交互/交互两条路都走 resolve_cli_continuation) ────

def test_cli_entry_uses_task_scoped_resolver():
    # 2026-10-23 迁移: 根 cli.py 是唯一实现, cli/cli.py 已改为薄适配层。
    root = Path(__file__).resolve().parents[2]
    src = (root / "cli.py").read_text(encoding="utf-8")
    assert "resolve_cli_continuation(_extra_args," in src
    assert "build_continuation_context()" not in src, (
        "CLI 不能再无 hint 地取全局最新断点"
    )
    wrapper = (root / "cli" / "cli.py").read_text(encoding="utf-8")
    assert "_entry.main()" in wrapper, "cli/cli.py 必须转发到根 cli.py 的唯一实现"
