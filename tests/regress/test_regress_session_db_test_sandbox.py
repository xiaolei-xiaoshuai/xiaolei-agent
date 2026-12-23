r"""回归守卫: 测试环境默认会话库必须落沙盒, 不许写生产 `~/.xiaolei` (2026-10-19)。

## 事故

`tests/conftest.py` 的"禁止写生产目录"保护是**替换 `builtins.open`** 实现的,
而 sqlite3 的写走 C 层 —— 完全绕得过去。于是默认库路径写死
`~/.xiaolei/session_standard.db` 的后果是: 每跑一轮 `scripts/run_tests.sh`,
生产库就多 ~29 条会话行 + ~160 条消息 (react_core 的 `running` 登记 +
`record_message`)。

实测 (跑一轮全量前后计数):

    running 5 → 5          (回收闸挡住后)
    complete 4768 → 4787    ← 测试残渣
    messages 34950 → 35114  ← 测试残渣

用户翻会话列表时看到的就是这些残渣 (生产库里 `sess_test123` 744 行 /
`test_e2e` 425 行 / `test-sid` 325 行之类)。

## 修法 (故意收得很窄, 生产行为逐字不变)

`default_db_path()`:
  1. `SESSION_DB_PATH` 被显式改过 (测试惯用 monkeypatch) → 尊重它
  2. `XIAOLEI_TEST_MODE=1` (conftest 每个测试都设) → 用 `XIAOLEI_STATE_DIR` 沙盒
  3. 其余 → 原样 `SESSION_DB_PATH` (= 生产默认, 真跑时行为不变)
"""

import os

import pytest

import core.memory.session_db_standard as sdb
from core.memory.session_db_standard import StandardSessionDB, default_db_path


@pytest.fixture(autouse=True)
def _restore_const():
    """本文件会改 SESSION_DB_PATH 常量, 用例结束恢复原值 (免得污染同文件后续用例)。"""
    original = sdb.SESSION_DB_PATH
    yield
    sdb.SESSION_DB_PATH = original


def test_default_path_sandboxed_in_test_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(sdb, "SESSION_DB_PATH", sdb._PRODUCTION_DB_PATH)
    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))

    assert default_db_path() == os.path.join(str(tmp_path), "session_standard.db")


def test_default_path_is_production_outside_test_mode(monkeypatch):
    """真实运行 (没有 XIAOLEI_TEST_MODE) 必须照样用生产库 —— 不许把闸焊死。"""
    monkeypatch.setattr(sdb, "SESSION_DB_PATH", sdb._PRODUCTION_DB_PATH)
    monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", "/tmp/should-be-ignored")

    assert default_db_path() == sdb._PRODUCTION_DB_PATH


def test_explicit_constant_override_wins(monkeypatch, tmp_path):
    """测试显式 monkeypatch 过常量 → 用那个路径 (别被沙盒顶掉)。"""
    explicit = tmp_path / "explicit.db"
    monkeypatch.setattr(sdb, "SESSION_DB_PATH", str(explicit))
    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "state"))

    assert default_db_path() == str(explicit)


def test_standard_db_no_arg_uses_sandbox_in_test_mode(tmp_path):
    """端到端: `StandardSessionDB()` 不带路径时, 建出来的库必须在沙盒里。"""
    db = StandardSessionDB()
    assert str(tmp_path) in db.db_path or "/xiaolei_test_state_" in db.db_path, \
        f"裸构造仍指向 {db.db_path} (测试会写脏生产库)"
    assert db.db_path != sdb._PRODUCTION_DB_PATH


def test_explicit_db_path_argument_still_wins(tmp_path):
    db = StandardSessionDB(str(tmp_path / "mine.db"))
    assert db.db_path == str(tmp_path / "mine.db")
