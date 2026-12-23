# tests/regress/test_regress_cancel_registry_files_read.py
"""回归: cancel_registry 合成的 partial 带 files_read (对齐 spawn 主路径)。

根因: 外层/兜底超时走 cancel_registry.synthesize_canceled_result 合成 partial,
旧实现只写 {rounds_done, phase, error} (cancel_registry.py:264-269), 不带
files_read; 而 spawn.py 的 _fail_partial/_idle_partial 已带 (d5e1e1e)。结果
66f701f4a195 这类 outer timeout 会话, 即便 files_touched 已落 metadata,
主代理也读不到已读文件清单 → 断点缺口。
修复: cancel_registry.py _finalize_session 构建 partial 时追加
"files_read": sess.metadata.get("files_touched", []), XML 显示非空才印计数。

守卫目标 (hermetic: 假 session manager, 无 LLM / 无网络):
  1) files_touched 非空 → 合成 partial 含 files_read 键且值来自 files_touched
  2) files_touched 不存在 → 合成 partial 的 files_read 落 [] (不 KeyError)
  3) XML 显示: files_read 非空才印 "files_read=N" 行, 空则不印
  4) 既有 partial 键存在 (M6 已写) 时, 不动既有 partial (保留原键, 不覆盖)
"""
import os
import sys
import tempfile

import pytest

from core.multi_agent_v2.agents.subagent import cancel_registry as cr_mod
from core.multi_agent_v2.agents.subagent import types as subagent_types


class _FakeSess:
    def __init__(self, sid="sid1", state="running", phase="acting", metadata=None, error=""):
        self.session_id = sid
        self.state = state
        self.phase = phase
        self.metadata = metadata if metadata is not None else {}
        self.error = error
        self.parent_session_id = "p1"
        self.end_time = 0.0
        self.start_time = 0.0


class _FakeMgr:
    def __init__(self, sessions=None):
        self._sessions = sessions or {}

    def get(self, sid):
        return self._sessions.get(sid)

    def _save_session(self, sess):
        pass


@pytest.fixture()
def fake_mgr(monkeypatch):
    mgr = _FakeMgr()
    monkeypatch.setattr(subagent_types, "get_session_manager", lambda: mgr)
    # cancel_registry 内部 lazy import types, 需 monkeypatch 模块属性
    monkeypatch.setattr(cr_mod, "_TERMINAL_STATES", subagent_types._TERMINAL_STATES, raising=False)
    return mgr, mgr


def _mk_registry():
    return cr_mod.CancelRegistry()


def test_files_read_populated_from_files_touched(fake_mgr):
    """1) files_touched 非空 → 合成 partial 的 files_read 值来自 files_touched。"""
    mgr, mgr_obj = fake_mgr
    sess = _FakeSess(metadata={"files_touched": ["a.py", "b.py"]})
    mgr_obj._sessions["sid1"] = sess
    # _finalize_session 内部 lazy import get_session_manager
    import core.multi_agent_v2.agents.subagent.types as _t
    orig_gsm = _t.get_session_manager
    _t.get_session_manager = lambda: mgr_obj

    reg = _mk_registry()
    state, partial = reg._finalize_session("sid1", "outer_timeout", "超时", False)
    try:
        assert state == "interrupted"
        assert partial is not None
        assert partial.get("files_read") == ["a.py", "b.py"]
    finally:
        _t.get_session_manager = orig_gsm


def test_files_read_empty_when_files_touched_absent(fake_mgr):
    """2) files_touched 不存在 → files_read 落 [] (不 KeyError)。"""
    mgr, mgr_obj = fake_mgr
    sess = _FakeSess(metadata={})
    mgr_obj._sessions["sid1"] = sess
    import core.multi_agent_v2.agents.subagent.types as _t
    orig_gsm = _t.get_session_manager
    _t.get_session_manager = lambda: mgr_obj

    reg = _mk_registry()
    state, partial = reg._finalize_session("sid1", "outer_timeout", "超时", False)
    try:
        assert partial is not None
        assert partial.get("files_read") == []
    finally:
        _t.get_session_manager = orig_gsm


def test_xml_shows_files_read_count_only_when_nonempty(fake_mgr):
    """3) synthesize XML: files_read 非空才印行, 空则不印。"""
    mgr, mgr_obj = fake_mgr
    sess = _FakeSess(metadata={"files_touched": ["a.py", "b.py", "c.py"]})
    mgr_obj._sessions["sid1"] = sess
    import core.multi_agent_v2.agents.subagent.types as _t
    orig_gsm = _t.get_session_manager
    _t.get_session_manager = lambda: mgr_obj

    reg = _mk_registry()
    reg.register_call("ck1")
    reg.register_session("sid1", call_key="ck1")
    out = reg.synthesize_canceled_result("ck1", trigger="outer_timeout", detail="超时")
    try:
        text = out.get("output", "")
        assert "files_read=3" in text, text
    finally:
        _t.get_session_manager = orig_gsm


def test_xml_no_files_read_line_when_empty(fake_mgr):
    """3b) files_read 空 → XML 不印 files_read 行。"""
    mgr, mgr_obj = fake_mgr
    sess = _FakeSess(metadata={})
    mgr_obj._sessions["sid1"] = sess
    import core.multi_agent_v2.agents.subagent.types as _t
    orig_gsm = _t.get_session_manager
    _t.get_session_manager = lambda: mgr_obj

    reg = _mk_registry()
    reg.register_call("ck2")
    reg.register_session("sid1", call_key="ck2")
    out = reg.synthesize_canceled_result("ck2", trigger="outer_timeout", detail="超时")
    try:
        text = out.get("output", "")
        assert "files_read=" not in text, text
    finally:
        _t.get_session_manager = orig_gsm


def test_existing_partial_not_overwritten(fake_mgr):
    """4) 既有 M6 partial 存在 → 保留原 partial (含原键), 不被新键覆盖。"""
    mgr, mgr_obj = fake_mgr
    sess = _FakeSess(
        metadata={
            "partial": {"rounds_done": 2, "phase": "acting", "error": "x", "files_read": ["z.py"]},
            "files_touched": ["a.py"],
        }
    )
    mgr_obj._sessions["sid1"] = sess
    import core.multi_agent_v2.agents.subagent.types as _t
    orig_gsm = _t.get_session_manager
    _t.get_session_manager = lambda: mgr_obj

    reg = _mk_registry()
    state, partial = reg._finalize_session("sid1", "outer_timeout", "超时", False)
    try:
        assert partial.get("rounds_done") == 2
        assert partial.get("files_read") == ["z.py"]  # 原 partial 的 files_read 保留, 非被 files_touched 覆盖
    finally:
        _t.get_session_manager = orig_gsm
