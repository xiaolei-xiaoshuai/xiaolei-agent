"""回归守卫: 项目级会话/记忆隔离 (2026-12-20)

钉死：
  ① XIAOLEI_SESSION_PROJECT_SCOPE 门控（默认开，0/off 回滚）
  ② 新会话 upsert 自动打 meta.project_id，显式传入的不覆盖
  ③ list / unfinished_candidates / session_overview 按项目过滤，
     老会话无标记仍全项目可见
  ④ CLI helper 的 --all / 门控关 → None
  ⑤ -c 空 hint 优先当前项目的断点
  ⑥ 项目记忆主源缺失时回退读 .xiaolei/memory 镜像
"""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import project_config as pc
from core.memory import project_memory as pm
from core.memory import session_db_standard as sdb
from core.memory import task_continuation as tc


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in (
        "XIAOLEI_SESSION_PROJECT_SCOPE", "XIAOLEI_PROJECT_MEMORY_MIRROR_READ",
        "XIAOLEI_PROJECT_MEMORY_MIRROR",
    ):
        monkeypatch.delenv(k, raising=False)
    pm.reset_projects_root()
    yield
    pm.reset_projects_root()


def _db(tmp_path):
    return sdb.StandardSessionDB(db_path=str(tmp_path / "s.db"))


def _insert_legacy(db, sid):
    """绕过 upsert 直接插一条无 project_id 的老会话（时间在 14 天窗口内）。"""
    from datetime import datetime
    now = datetime.now().isoformat(timespec="seconds")
    db._conn.execute(
        "INSERT INTO sessions (id,status,lifecycle_flags,model_config,"
        "created_at,updated_at,meta_json) VALUES (?,?,?,?,?,?,?)",
        (sid, "interrupted", "{}", "{}", now, now, "{}"),
    )
    db._conn.commit()


class TestScopeGate:
    def test_default_on(self):
        assert sdb.project_scope_on() is True

    @pytest.mark.parametrize("val", ["0", "off", "false", "NO"])
    def test_off(self, val, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SESSION_PROJECT_SCOPE", val)
        assert sdb.project_scope_on() is False

    def test_off_stops_tagging(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("XIAOLEI_SESSION_PROJECT_SCOPE", "0")
        db = _db(tmp_path)
        db.upsert("sid", status="interrupted")
        meta = json.loads(db.get_session_row("sid")["meta_json"])
        assert "project_id" not in meta


class TestTagging:
    def test_upsert_tags_current_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        db = _db(tmp_path)
        db.upsert("sid", status="interrupted")
        meta = json.loads(db.get_session_row("sid")["meta_json"])
        assert meta["project_id"] == pc.current_project_id()

    def test_explicit_project_id_kept(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        db = _db(tmp_path)
        db.upsert("sid", status="interrupted", meta={"project_id": "explicit", "task": "t"})
        meta = json.loads(db.get_session_row("sid")["meta_json"])
        assert meta["project_id"] == "explicit"
        assert meta["task"] == "t"


class TestFiltering:
    def test_list_only_current_project(self, tmp_path, monkeypatch):
        a, b = tmp_path / "A", tmp_path / "B"
        a.mkdir(); b.mkdir()
        db = _db(tmp_path)
        monkeypatch.chdir(a)
        pid_a = pc.current_project_id()
        db.upsert("a1", status="interrupted")
        monkeypatch.chdir(b)
        pid_b = pc.current_project_id()
        db.upsert("b1", status="interrupted")
        _insert_legacy(db, "legacy")
        assert pid_a != pid_b

        ids = {r["id"] for r in db.list(project_id=pid_a)}
        assert "a1" in ids and "b1" not in ids
        assert "legacy" in ids, "老会话无标记 → 全项目可见"

    def test_list_without_filter_is_unchanged(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        db = _db(tmp_path)
        db.upsert("a", status="interrupted")
        db.upsert("b", status="complete")
        assert {r["id"] for r in db.list()} == {"a", "b"}

    def test_unfinished_candidates_filter(self, tmp_path, monkeypatch):
        a, b = tmp_path / "A", tmp_path / "B"
        a.mkdir(); b.mkdir()
        db = _db(tmp_path)
        monkeypatch.chdir(a); pid_a = pc.current_project_id()
        db.upsert("a1", status="interrupted")
        monkeypatch.chdir(b); pid_b = pc.current_project_id()
        db.upsert("b1", status="interrupted")
        _insert_legacy(db, "legacy")

        ids = {r["id"] for r in db.unfinished_candidates(project_id=pid_a)}
        assert "a1" in ids and "b1" not in ids and "legacy" in ids

    def test_session_overview_passes_filter(self):
        from core.conversation_threads import ConversationThreadManager
        src = Path(ConversationThreadManager.__module__.replace(".", "/") + ".py")
        text = (PROJECT_ROOT / src).read_text(encoding="utf-8")
        assert "project_id=project_id" in text

    def test_cli_helper_all_and_off(self, monkeypatch):
        from cli.handlers import session_handler as sh
        assert sh._session_project_id(all_projects=True) is None
        monkeypatch.setenv("XIAOLEI_SESSION_PROJECT_SCOPE", "0")
        assert sh._session_project_id() is None

    def test_cli_helper_returns_current(self, tmp_path, monkeypatch):
        from cli.handlers import session_handler as sh
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)
        assert sh._session_project_id() == pc.current_project_id()


class TestContinuation:
    def test_empty_hint_prefers_current_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        pid = pc.current_project_id()
        goals = [
            {"task": "其它项目的活", "session_id": "other",
             "project_id": "elsewhere", "exit_reason": "round_limit"},
            {"task": "本项目的活", "session_id": "mine",
             "project_id": pid, "exit_reason": "round_limit"},
        ]
        monkeypatch.setattr(tc, "_all_unfinished", lambda: goals)
        assert tc.find_last_unfinished()["session_id"] == "mine"

    def test_no_match_falls_back_to_latest(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        goals = [
            {"task": "最新", "session_id": "latest",
             "project_id": "elsewhere", "exit_reason": "round_limit"},
        ]
        monkeypatch.setattr(tc, "_all_unfinished", lambda: goals)
        assert tc.find_last_unfinished()["session_id"] == "latest"

    def test_explicit_hint_still_wins(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        pid = pc.current_project_id()
        goals = [
            {"task": "修登录", "session_id": "a", "project_id": pid, "exit_reason": "round_limit"},
            {"task": "修支付", "session_id": "b", "project_id": "other", "exit_reason": "round_limit"},
        ]
        monkeypatch.setattr(tc, "_all_unfinished", lambda: goals)
        assert tc.find_last_unfinished("修支付")["session_id"] == "b"


class TestMemoryMirrorRead:
    def test_read_memory_falls_back(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        pm.set_projects_root(str(tmp_path / "projects"))
        mirror = tmp_path / ".xiaolei" / "memory"
        mirror.mkdir(parents=True)
        (mirror / "project.md").write_text("## 架构\n镜像里的记忆", encoding="utf-8")
        assert "镜像里的记忆" in pm.read_memory("project")

    def test_get_project_context_falls_back(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        pm.set_projects_root(str(tmp_path / "projects"))
        mirror = tmp_path / ".xiaolei" / "memory"
        mirror.mkdir(parents=True)
        (mirror / "MEMORY.md").write_text("# 项目记忆索引\n镜像索引", encoding="utf-8")
        (mirror / "project.md").write_text("## 架构\n镜像里的记忆", encoding="utf-8")
        out = pm.get_project_context()
        assert "镜像索引" in out

    def test_switch_off(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("XIAOLEI_PROJECT_MEMORY_MIRROR_READ", "0")
        pm.set_projects_root(str(tmp_path / "projects"))
        mirror = tmp_path / ".xiaolei" / "memory"
        mirror.mkdir(parents=True)
        (mirror / "project.md").write_text("## 架构\n镜像里的记忆", encoding="utf-8")
        assert pm.read_memory("project") == ""
