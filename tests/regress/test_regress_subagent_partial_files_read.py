# tests/regress/test_regress_subagent_partial_files_read.py
"""步骤级断点 — 子代理 partial 带"已读文件清单", 中途掐断续接不从头重做。

根因 (2026-10-09, 方案②粒度洞):
  子代理被中途掐断 (超时 / 异常 / idle) 时, partial 只有 rounds_done/phase/error。
  rounds_done 只记"已完成轮数", 记不到"第 N 轮已读哪几个文件" → 续接时主代理
  无从知道哪些文件已探过, 像从 0 开始重做。
  实锤: 66f701f4a195 (30s 硬超时, rounds_done=0 但第 1 轮已读完若干文件, 进度无处记)。

  修法 (非"取消分支补写 rounds_done" — 那只会写同样的值):
  把"已读/已写文件清单"作为纯增量字段 files_read 落进 partial:
    - react_core._touched_file_paths(ctx): 从 ctx.tool_results 抽已成功
      read_file/write_file/edit_file 的路径 (去重 + 最近 30), 纯函数永不抛
    - react_core M6 轮末写点: 调 persist_subagent_checkpoint(files_touched=...)
    - spawn.persist_subagent_checkpoint: 新增 files_touched 参数 → sess.metadata
    - spawn 超时/异常/idle 分支: _fail_partial / _idle_partial 带
      files_read = session.metadata.get("files_touched", [])  (老 JSON 无键 → [], 不 break)
    - spawn <partial> XML: 非空才输出 files_read= 行

  rounds_done 语义完全不动 — 本守卫只验"增量字段", 不碰轮次计数。

守卫点 (全 hermetic: 临时目录 / 内存会话管理器, 不碰生产 ~/.xiaolei):
  1. _touched_file_paths: 抽路径 / 过滤失败 / 去重 / 最近 30 封顶 / 坏数据不抛
  2. persist_subagent_checkpoint(files_touched=...) 写入 metadata + 老会话缺键兜底
  3. <partial> XML: 非空带 files_read, 空不带
"""
import inspect
import os
from types import SimpleNamespace

import pytest

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.multi_agent_v2.agents.subagent import types as sub_types
from core.multi_agent_v2.agents.subagent.types import AgentProfile


def _tr(name: str, path: str, success: bool = True) -> dict:
    """造一条 tool_results 条目 (和 react_core:1718 的真实形状一致)。"""
    return {
        "tool_call": {"name": name, "arguments": {"path": path}},
        "success": success,
        "result": {},
        "quality": "ok",
    }


def _ctx(tool_results):
    return SimpleNamespace(tool_results=tool_results)


# ═════════════════════════════════════════════════════════════════
# 1. _touched_file_paths 纯函数
# ═════════════════════════════════════════════════════════════════

class TestTouchedFilePaths:
    def test_extracts_successful_read_write_edit(self):
        out = react_mod._touched_file_paths(_ctx([
            _tr("read_file", "a.py"),
            _tr("write_file", "b.md"),
            _tr("edit_file", "c.py"),
        ]))
        assert out == ["a.py", "b.md", "c.py"], out

    def test_filters_failed_calls(self):
        # 失败的 read 不算"已读", 只有成功的进清单
        out = react_mod._touched_file_paths(_ctx([
            _tr("read_file", "a.py", success=False),
            _tr("read_file", "b.py", success=True),
        ]))
        assert out == ["b.py"], out

    def test_ignores_non_file_tools(self):
        out = react_mod._touched_file_paths(_ctx([
            {"tool_call": {"name": "execute_shell", "arguments": {"command": "ls"}},
             "success": True, "result": {}, "quality": "ok"},
            _tr("read_file", "x.py"),
        ]))
        assert out == ["x.py"], out

    def test_dedup_and_keeps_recent_cap(self):
        # 去重 + 只留最近 30 (第 35 个起最早的被裁掉)
        trs = [_tr("read_file", f"f{i}.py") for i in range(35)]
        trs.append(_tr("read_file", "f0.py"))  # 重复 → 不新增
        out = react_mod._touched_file_paths(_ctx(trs))
        assert len(out) == 30, f"必须封顶 30, got {len(out)}"
        # 保留的是最近 30 条: f5..f34 (f0-f4 被裁, f0 重复不占位)
        assert out[-1] == "f34.py", out[-3:]
        assert out[0] == "f5.py", out[:2]

    def test_expanduser_and_filepath_key(self):
        out = react_mod._touched_file_paths(_ctx([
            {"tool_call": {"name": "read_file", "arguments": {"filepath": "~/d.py"}},
             "success": True, "result": {}, "quality": "ok"},
        ]))
        assert out == [os.path.expanduser("~/d.py")], out

    def test_empty_and_never_raises(self):
        assert react_mod._touched_file_paths(_ctx([])) == []
        assert react_mod._touched_file_paths(_ctx(None)) == []
        # 坏条目 (缺 tool_call / arguments 非 dict) 不抛
        assert react_mod._touched_file_paths(_ctx([
            {"success": True},
            {"tool_call": None, "success": True},
            {"tool_call": {"name": "read_file", "arguments": 123}, "success": True},
        ])) == []


# ═════════════════════════════════════════════════════════════════
# 2. persist_subagent_checkpoint(files_touched=...) 写 metadata
# ═════════════════════════════════════════════════════════════════

class _InMemoryMgr:
    """内存会话管理器 — 只验 metadata 字段, 不落盘。"""

    def __init__(self):
        self._sessions = {}

    def get(self, sid):
        return self._sessions.get(sid)

    def create(self, parent_id="", profile=AgentProfile.GENERAL, task="", **meta):
        s = sub_types.SubagentSession.create(parent_id, profile, task, **meta)
        self._sessions[s.session_id] = s
        return s

    def _save_session(self, session):
        pass


def test_checkpoint_writes_files_touched_to_metadata(monkeypatch):
    mgr = _InMemoryMgr()
    sess = mgr.create("p", AgentProfile.ANALYZE, "分析任务")
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: mgr)

    ok = spawn_mod.persist_subagent_checkpoint(
        sess.session_id, phase="acting", rounds_done=2,
        files_touched=["/x/a.py", "/x/b.md"],
    )
    assert ok is True
    assert sess.metadata["files_touched"] == ["/x/a.py", "/x/b.md"]


def test_checkpoint_without_files_touched_leaves_metadata_untouched(monkeypatch):
    """不传 files_touched → 不写该键 (老调用方零回归)。"""
    mgr = _InMemoryMgr()
    sess = mgr.create("p", AgentProfile.ANALYZE, "分析任务")
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: mgr)

    assert spawn_mod.persist_subagent_checkpoint(sess.session_id, rounds_done=1) is True
    assert "files_touched" not in sess.metadata


# ═════════════════════════════════════════════════════════════════
# 3. <partial> XML: 非空带 files_read, 空不带
# ═════════════════════════════════════════════════════════════════

def _partial_xml(partial):
    """复刻 spawn.task() 里 <partial> 节点拼装逻辑 (同一构造, 便于直接断言)。"""
    if not partial:
        return ""
    _files_read = partial.get("files_read", []) or []
    _files_line = f"files_read={_files_read}\n" if _files_read else ""
    return (
        f"\n<partial>\n"
        f"rounds_done={partial.get('rounds_done', '?')}\n"
        f"phase={partial.get('phase', '?')}\n"
        f"error={partial.get('error', '')}\n"
        f"{_files_line}"
        f"</partial>\n"
    )


def test_partial_xml_shows_files_read_when_present():
    xml = _partial_xml({
        "rounds_done": 0, "phase": "blocked",
        "error": "子代理执行超时 (30s)",
        "files_read": ["/p/a.py", "/p/b.py"],
    })
    assert "files_read=[" in xml, xml
    assert "/p/a.py" in xml and "/p/b.py" in xml


def test_partial_xml_omits_files_read_line_when_empty():
    xml = _partial_xml({"rounds_done": 0, "phase": "blocked",
                       "error": "x", "files_read": []})
    assert "files_read=" not in xml, f"空清单不应输出 files_read 行: {xml}"


# ═════════════════════════════════════════════════════════════════
# 4. 接线守卫 (源码级) — 防"helper 写了但没接到 M6 写点/partial"
# ═════════════════════════════════════════════════════════════════

class TestWiring:
    def test_react_m6_wires_files_touched(self):
        src = inspect.getsource(react_mod)
        assert "files_touched=_touched_file_paths(ctx)" in src, \
            "react_core M6 轮末写点必须把 files_touched 传给 persist_subagent_checkpoint"

    def test_spawn_partial_uses_files_touched(self):
        src = inspect.getsource(spawn_mod.spawn_subagent)
        assert 'session.metadata.get("files_touched", [])' in src, \
            "spawn 超时/异常 partial 必须从 metadata['files_touched'] 取 files_read (缺键兜底 [])"

    def test_spawn_task_xml_has_files_read(self):
        src = inspect.getsource(spawn_mod.task)
        assert "files_read" in src, "task() 的 <partial> 节点必须展示 files_read"


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
