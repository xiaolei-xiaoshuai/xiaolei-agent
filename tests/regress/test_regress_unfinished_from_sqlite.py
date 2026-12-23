"""回归守卫: `-c list` 的主源必须是**会话库**(SQLite), 不是 goals/ 便利贴。

## 为什么 (2026-10-27)

便利贴只在"正常收尾"时写。Ctrl-C / 硬超时 / 进程被杀, 主循环根本没走完,
便利贴永远是空的 —— 于是"我明明干到一半"在 `-c list` 里看不见。

会话库不一样: 每一条消息/工具结果都是**实时**落库的, 中断也留着。

## 本测试守的行为

1. 只有会话库行、没有 goals/ 文件 → 清单能列出（这是今天那个 bug 的正解）
2. 合并去重: 同一会话在两边都有 → 只出现一次，主源优先
3. 排除: 网页端(source=web) / 子代理(parent_id) / 零消息 / 已完成 / 已 done
4. 老的 goals/*.json（无 session_id）仍能列出 —— 兼容期不能断老断点

## C10 翻转后（2026-11-18）

主源翻为 runs/ + 账本，SQLite 降级为兼容兜底。本文件仍守 SQLite 兜底行为
（C10 之前的老会话），但需 monkeypatch `HISTORY_ROOT` 防止生产账本被 ① 源捞进
清单。`_hermetic_ledger` autouse fixture 处理这一点。
"""

import json
from datetime import datetime, timedelta

import pytest

from core.memory import conversation_ledger as _cl_mod
from core.memory import run_state
from core.memory import task_continuation as tc
from core.memory.session_db_standard import StandardSessionDB


@pytest.fixture(autouse=True)
def _hermetic_ledger(tmp_path, monkeypatch):
    """把账本根锁到 tmp，防止生产 ~/.xiaolei/history 被 list_unfinished ① 源捞进。

    注：HISTORY_ROOT 在 `list_all_sessions()` 里动态读模块属性，monkeypatch 有效。
    """
    monkeypatch.setattr(_cl_mod, "HISTORY_ROOT", tmp_path / "history")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))


def _ago(days: int) -> str:
    """相对时间戳 `days` 天前。

    2026-11-05 迁移：`run_state.list_unfinished` 默认只取最近 14 天
    (`unfinished_candidates(days=14)`)，本文件原来写死 2026-10-20/27 —— 时间一到
    窗口外就被滤掉，`test_sorted_by_updated_at_desc` 在 11-05 变成红（时间炸弹）。
    改相对时间，相对顺序不变，跑多久都不会自己烂。
    """
    return (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")


def _seed(sid: str, task: str, *, status: str = "interrupted",
          exit_reason: str = "user_aborted", updated_at: str = "",
          msgs: int = 2, source: str = "", parent_id: str = "") -> None:
    updated_at = updated_at or _ago(1)
    meta = {"task": task}
    if exit_reason:
        meta["exit_reason"] = exit_reason
    if source:
        meta["source"] = source
    db = StandardSessionDB()
    db.upsert(sid, status=status, parent_id=parent_id or None, meta=meta,
              updated_at=updated_at, created_at=updated_at)
    for i in range(msgs):
        db.record_message(sid, "user" if i == 0 else "tool", f"msg-{i}")


def _write_legacy_goal(task: str, exit_reason: str = "middleware_kill_plan",
                       session_id: str = "") -> None:
    d = tc._goals_dir()
    d.mkdir(parents=True, exist_ok=True)
    g = {"task": task, "exit_reason": exit_reason, "rounds_done": 1,
         "max_rounds": 10, "saved_at": "2026-10-26T10:00:00",
         "files_written": [], "progress_note": "搜完了, 还没写"}
    if session_id:
        g["session_id"] = session_id
    (d / f"{abs(hash(task)) % 10**16:016x}.json").write_text(
        json.dumps(g, ensure_ascii=False), encoding="utf-8")


class TestPrimarySourceIsSqlite:
    def test_sqlite_only_session_is_listed(self):
        _seed("aaaa1111", "搜索百度热搜并写报告")
        goals = tc._all_unfinished()
        assert [g["session_id"] for g in goals] == ["aaaa1111"]
        assert goals[0]["task"] == "搜索百度热搜并写报告"
        assert goals[0]["source"] == "sqlite"

    def test_render_shows_human_label(self):
        _seed("aaaa1111", "搜索百度热搜并写报告")
        out = tc.render_unfinished_list()
        assert "搜索百度热搜并写报告" in out
        assert "手动中断" in out
        assert "user_aborted" in out  # 原始原因保留, 便于排查

    def test_running_status_without_reason_counts_as_unfinished(self):
        _seed("bbbb2222", "跑到一半进程被杀了", status="running", exit_reason="")
        assert [g["session_id"] for g in tc._all_unfinished()] == ["bbbb2222"]
        assert tc._all_unfinished()[0]["exit_reason"] == "interrupted"

    def test_sorted_by_updated_at_desc(self):
        _seed("old00001", "旧任务", updated_at=_ago(3))
        _seed("new00001", "新任务", updated_at=_ago(1))
        assert [g["session_id"] for g in tc._all_unfinished()] == ["new00001", "old00001"]

    def test_round_and_files_metadata_preserved(self):
        db = StandardSessionDB()
        _seed("meta0001", "写报告")
        db.patch_meta("meta0001", rounds_done=3, max_rounds=10,
                      files_written=["/Users/Admin/Desktop/报告.md"],
                      progress_note="搜完了")
        g = tc._all_unfinished()[0]
        assert g["rounds_done"] == 3 and g["max_rounds"] == 10
        assert g["files_written"] == ["/Users/Admin/Desktop/报告.md"]
        assert g["progress_note"] == "搜完了"


class TestExclusions:
    def test_web_session_excluded(self):
        _seed("web00001", "网页端任务", source="web")
        assert tc._all_unfinished() == []

    def test_subagent_excluded(self):
        _seed("sub00001", "子代理任务", parent_id="parent01")
        assert tc._all_unfinished() == []

    def test_no_messages_excluded(self):
        _seed("empty001", "只登记了没干活", msgs=0)
        assert tc._all_unfinished() == []

    def test_completed_excluded(self):
        _seed("done0001", "已完成", status="complete",
              exit_reason="completed_with_answer")
        assert tc._all_unfinished() == []

    def test_done_marker_excluded(self):
        _seed("done0002", "已写 done 标记", status="interrupted",
              exit_reason="user_aborted")
        run_state.mark_done("done0002", "completed_with_answer")
        assert tc._all_unfinished() == []

    def test_hidden_excluded(self):
        _seed("hide0001", "已隐藏的会话")
        StandardSessionDB().upsert(
            "hide0001", status="interrupted",
            meta={"task": "已隐藏的会话", "exit_reason": "user_aborted"},
            lifecycle_flags={"hidden": True},
            updated_at=_ago(1),
        )
        assert tc._all_unfinished() == []


class TestMergeWithLegacyGoals:
    def test_same_session_deduped_once(self):
        _seed("dupe0001", "写报告")
        _write_legacy_goal("写报告", session_id="dupe0001")
        goals = tc._all_unfinished()
        assert [g["session_id"] for g in goals] == ["dupe0001"]
        # 主源没有 progress_note 时, 兼容源补上
        assert goals[0]["progress_note"] == "搜完了, 还没写"

    def test_legacy_goal_without_session_still_listed(self):
        _write_legacy_goal("老断点任务")
        goals = tc._all_unfinished()
        assert len(goals) == 1
        assert goals[0]["task"] == "老断点任务"
        assert goals[0]["source"] if "source" in goals[0] else True

    def test_both_sources_listed_newest_first(self):
        _seed("sq000001", "新中断任务", updated_at=_ago(1))
        _write_legacy_goal("旧断点任务")  # saved_at 2026-10-26
        tasks = [g["task"] for g in tc._all_unfinished()]
        assert tasks == ["新中断任务", "旧断点任务"]


class TestNoiseAndShells:
    """测试残渣 / workflow 子阶段不能把真任务埋掉；续接壳不能重复占位。"""

    def test_test_residue_sid_excluded(self):
        _seed("ex_300cc930", "在桌面写一个超级马里奥")
        _seed("democont-0003", "分析 /tmp/demo3 项目")
        assert tc._all_unfinished() == []

    def test_workflow_and_subagent_prompts_excluded(self):
        _seed("wf000001", "<workflow_context>\n## 当前阶段\n并行分析")
        _seed("subp0001", "You are a code analyst. You deeply read, search…")
        assert tc._all_unfinished() == []

    def test_legacy_goal_noise_excluded(self):
        _write_legacy_goal("<workflow_context>\n## 当前阶段\n并行分析",
                           session_id="ex_afd421e5")
        assert tc._all_unfinished() == []

    def test_continuation_shell_displayed_as_original_task(self):
        shell = (
            "继续上次未完成任务\n\n<任务接续> 上一次会话未完成任务（<会话即状态> 续接）。"
            "权威状态在会话全量 …\n会话 id: aaaa1111\n"
            "原任务: 搜索百度热搜并写报告\n中断前进度: 搜完了\n"
        )
        assert tc._display_task(shell) == "搜索百度热搜并写报告"

    def test_same_task_two_sessions_kept_newest(self):
        _seed("att00001", "写周报", updated_at=_ago(2))
        _seed("att00002", "写周报", updated_at=_ago(1))
        goals = tc._all_unfinished()
        assert [g["session_id"] for g in goals] == ["att00002"]
        assert "共 1 个" in tc.render_unfinished_list()
