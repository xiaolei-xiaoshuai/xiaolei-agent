"""回归守卫: 会话登记失败必须"吵", 不许静默（环境即记忆·第一步, 2026-10-27）。

现场 (真机, CLI):
    一个正常跑完的 run, SQLite 里**没有**它的行 —— 但 `~/.xiaolei/runs/<sid>/`
    的 task.md/notes.md 明明写出来了。于是 `-c list` 看不见这条任务:
    痕迹在、清单丢, 用户以为"这事没发生过"。

根因:
    `run_react` 开工时登记会话的那段整块包在 `try/except Exception: logger.debug` 里,
    数据库一忙(busy/locked)就静默放弃; 更糟的是 `ctx._session_id = _sid0` 也在这个
    try 里 —— 登记失败连 id 都不落地, 后面的消息/痕迹可能落到一个 SQLite 里
    不存在的随机 id 上。

修法:
    1. 先把 `ctx._session_id` 钉死, 再登记（id 不许因为登记失败而漂）
    2. 登记抽成 `_register_session_row()`: 重试 1 次, 最终失败打 WARNING 带 sid+原因
    3. 控制台同步给一行黄字提示, 不让人以为一切正常

C10 (2026-11-18) 迁移注记（守卫永不删除, 逐条注明原断言）:
    agent 流水不再写 SQLite `sessions` 表 —— `_register_session_row` 变 C10 墓碑
    （no-op 恒 True）, 原 incident 的「-c list 看不见会话」改由 JSONL 账本 SoT
    （C1–C10 收敛线）承接; 「失败要吵」语义迁移为: no-op 不可失败 + run_react
    保留的登记打印行 + 账本写缝留痕。本文件 4 个断言 upsert 的用例全部迁移为
    **零 upsert 负断言**（`_FakeDB` 保留 —— 任何把 SQLite 写路径加回来的改动会先红）。
"""

import pytest

from core.multi_agent_v2.agents import react_core


class _FakeDB:
    def __init__(self, fail_times: int = 0):
        self.fail_times = fail_times
        self.calls = []

    def upsert(self, sid, **kw):
        self.calls.append((sid, kw))
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("database is locked")


@pytest.fixture()
def fake_db(monkeypatch):
    """把 StandardSessionDB 换成假货 —— 只测登记动作本身, 不碰真库。"""
    holder = {}

    def _install(fail_times: int = 0):
        db = _FakeDB(fail_times=fail_times)
        holder["db"] = db
        import core.memory.session_db_standard as sdb
        monkeypatch.setattr(sdb, "StandardSessionDB", lambda *a, **k: db)
        return db

    return _install


class TestRegisterSessionRow:
    def test_c10_retired_no_sessions_write(self, fake_db):
        """原 test_success_registers_once（C10 迁移）：登记 no-op 返 True, 零 upsert。"""
        db = fake_db(fail_times=0)
        assert react_core._register_session_row("reg001", "写个报告") is True
        assert db.calls == [], "C10: agent 流水不得再写 SQLite sessions 表"

    def test_c10_no_retry_semantics_gone(self, fake_db):
        """原 test_retries_once_then_succeeds（C10 迁移）：无写可重试 —— 假库失败也零调用。"""
        db = fake_db(fail_times=1)
        assert react_core._register_session_row("reg002", "任务") is True
        assert db.calls == []

    def test_c10_failure_mode_gone_returns_true(self, fake_db):
        """原 test_final_failure_logs_warning_with_sid（C10 迁移）：no-op 永不失败,
        旧 WARNING 语义随停写消失（「吵」改由登记打印行 + 账本写缝承担）。"""
        fake_db(fail_times=99)
        assert react_core._register_session_row("reg003", "任务") is True

    def test_c10_task_meta_no_longer_persisted(self, fake_db):
        """原 test_task_is_truncated_to_500（C10 迁移）：meta.task 截断语义随停写消失。"""
        db = fake_db(fail_times=0)
        assert react_core._register_session_row("reg004", "长" * 900) is True
        assert db.calls == []

    def test_empty_sid_noop(self, fake_db):
        db = fake_db(fail_times=0)
        assert react_core._register_session_row("", "任务") is False
        assert db.calls == []
