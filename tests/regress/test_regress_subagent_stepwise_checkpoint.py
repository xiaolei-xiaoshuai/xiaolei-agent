# tests/regress/test_regress_subagent_stepwise_checkpoint.py
"""P0-1 回归守卫: 子代理断点从"轮末写"改成"每步写"

## 事故 (2026-10-20, deerflow 真实 CLI 测试)

4 个 explore 子代理分析 29MB 项目, 300s 外层超时同时被掐断:

    日志:  0411fc8a 12 次工具调用 / b3918814 2 次 / 31d5a8ea 8 次 / 1a23290d 1 次
    日志:  涉及 20 个不同文件路径
    断点:  files_read=[]  did_read=[]  rounds_done=0   ← 全空

## 根因

`files_touched` 只在 **轮末** checkpoint 落盘 (`run_react` 轮末)。
一轮上限 15 步, 每步一次 LLM 往返 (实测 20-25s, 含 429 退避) → 一轮 > 300s;
hard-timeout 在**轮中**触发时, 轮末写点从未执行 → partial 全空。
后果: 主代理看到"什么都没干", `-c` 续接也无从接起, 只能从头重做。

## 修法

`react_core._persist_step_checkpoint(ctx)` — 每次工具批之后落一次
(read/write/edit_file 成功路径从 `ctx.tool_results` 现取), 清单无变化则不写盘。
只对 `_is_subagent` 生效。

守卫: 轮次还是 0 (第一轮没跑完) 时也必须写出 files_touched。
"""
import inspect
from types import SimpleNamespace

import core.multi_agent_v2.agents.react_core as rc
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod


def _read(path):
    return {
        "tool_call": {"name": "read_file", "arguments": {"path": path}},
        "success": True,
        "result": {"content": "x"},
    }


def _ctx(tool_results, subagent=True, rounds=0, sid="sess-step-1"):
    return SimpleNamespace(
        _is_subagent=subagent,
        session_id=sid,
        react_depth=rounds,
        tool_results=list(tool_results),
    )


class TestStepwiseCheckpoint:
    def test_persists_mid_first_round(self, monkeypatch):
        """核心语义: 轮次=0 (第一轮还没跑完) 也要有 files_touched。"""
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append((sid, kw)))

        ctx = _ctx([_read("/tmp/a.py"), _read("/tmp/b.py")], rounds=0)
        assert rc._persist_step_checkpoint(ctx) is True

        assert len(calls) == 1
        sid, kw = calls[0]
        assert sid == "sess-step-1"
        assert kw["rounds_done"] == 0
        assert kw["files_touched"] == ["/tmp/a.py", "/tmp/b.py"]
        assert kw["files_touched_split"]["did_read"] == ["/tmp/a.py", "/tmp/b.py"]

    def test_no_rewrite_when_unchanged(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append((sid, kw)))

        ctx = _ctx([_read("/tmp/a.py")])
        assert rc._persist_step_checkpoint(ctx) is True
        assert rc._persist_step_checkpoint(ctx) is False       # 清单没变
        assert len(calls) == 1

    def test_new_file_triggers_second_write(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append((sid, kw)))

        ctx = _ctx([_read("/tmp/a.py")])
        rc._persist_step_checkpoint(ctx)
        ctx.tool_results.append(_read("/tmp/c.py"))
        assert rc._persist_step_checkpoint(ctx) is True
        assert len(calls) == 2
        assert calls[1][1]["files_touched"] == ["/tmp/a.py", "/tmp/c.py"]

    def test_main_agent_does_not_write(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append((sid, kw)))
        ctx = _ctx([_read("/tmp/a.py")], subagent=False)
        assert rc._persist_step_checkpoint(ctx) is False
        assert calls == []

    def test_failed_reads_not_counted(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append((sid, kw)))
        bad = {"tool_call": {"name": "read_file", "arguments": {"path": "/tmp/x.py"}},
               "success": False, "result": {"error": "boom"}}
        ctx = _ctx([bad, _read("/tmp/ok.py")])
        rc._persist_step_checkpoint(ctx)
        assert calls[0][1]["files_touched"] == ["/tmp/ok.py"]

    def test_persist_exception_is_swallowed(self, monkeypatch):
        def _boom(*a, **kw):
            raise RuntimeError("disk full")
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint", _boom)
        ctx = _ctx([_read("/tmp/a.py")])
        assert rc._persist_step_checkpoint(ctx) is False       # 不抛

    def test_mcp_read_text_file_counts(self):
        """MCP filesystem 的 read_text_file 也算\"已读\"。

        实测 (2026-10-20 复测): 子代理会挑 MCP 的 `read_text_file` 而不是内置
        `read_file`。只认内置名 → 断点对一半的执行视而不见
        (e2b8c34c3909 保住了 1 个文件, 309b000db286 全程读文件却记 0 条)。
        """
        mcp = {
            "tool_call": {"name": "read_text_file", "arguments": {"path": "/tmp/mcp.md"}},
            "success": True,
            "result": {"content": "x"},
        }
        ctx = _ctx([mcp])
        assert rc._touched_file_paths(ctx) == ["/tmp/mcp.md"]
        assert rc._touched_file_split(ctx)["did_read"] == ["/tmp/mcp.md"]

    def test_idempotent_without_tool_results(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append((sid, kw)))
        ctx = _ctx([])
        rc._persist_step_checkpoint(ctx)
        assert calls[0][1]["files_touched"] == []


class TestStepwiseWiring:
    def test_on_tool_invoke_calls_step_checkpoint(self):
        """接线守卫: 步骤级断点必须挂在 on_tool_invoke (每次工具批之后)。"""
        src = inspect.getsource(rc.ReActCoreMiddleware.on_tool_invoke)
        assert "_persist_step_checkpoint(ctx)" in src, (
            "on_tool_invoke 必须调用 _persist_step_checkpoint — 否则又回到"
            "\"只写轮末\" 的老路 (轮中掐断 = 断点全空)")

    def test_checkpoint_is_after_tool_results_append(self):
        """必须排在结果落 ctx.tool_results 之后, 否则读不到本步的文件。"""
        src = inspect.getsource(rc.ReActCoreMiddleware.on_tool_invoke)
        i_append = src.find("ctx.tool_results.append(")
        i_ckpt = src.find("_persist_step_checkpoint(ctx)")
        assert i_append != -1 and i_ckpt != -1
        assert i_append < i_ckpt

    def test_round_end_checkpoint_still_present(self):
        """轮末写点保留 (轮跑完时更完整的快照), 不是二选一。"""
        src = inspect.getsource(rc.run_react)
        assert "files_touched=_touched_file_paths(ctx)" in src


class TestCheckpointNotWipedByCompaction:
    """二轮复测 (2026-10-20): 上下文压缩后断点曾被空列表覆盖.

    现场 (xl_deerflow6.log / 子代理快照):
      - `d193e223358f` 打了 14 次工具调用（read_file 读了 deerflow、README.md、
        backend、frontend、docker …），终态 `files_touched=[]`；
      - 同一批 `2f9357200fe6` / `258610e85875` 却各有 2 / 1 条。

    根因: `_persist_step_checkpoint` 每次从 `ctx.tool_results` **现算**清单并覆盖写盘。
    P1/滑窗压缩会裁剪 `tool_results` → 下一批算出来的清单变短甚至为空 →
    **把已经落盘的断点擦掉**。谁被擦，取决于它最后一批之前有没有被压缩。

    断点语义是"碰过哪些文件"（append-only），必须合并、永不缩短。
    """

    def test_empty_after_compaction_keeps_previous(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append(kw))

        ctx = _ctx([_read("/tmp/a.py"), _read("/tmp/b.py"), _read("/tmp/c.py")])
        assert rc._persist_step_checkpoint(ctx) is True
        assert len(calls[-1]["files_touched"]) == 3

        # 模拟压缩: tool_results 被裁空
        ctx.tool_results = []
        rc._persist_step_checkpoint(ctx)
        # 没变化 → 不重复写盘；即便写了也不能变短
        assert len(calls[-1]["files_touched"]) == 3, "断点被压缩后清空了"

    def test_shrunk_list_merges_not_overwrites(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append(kw))

        ctx = _ctx([_read("/tmp/a.py"), _read("/tmp/b.py"), _read("/tmp/c.py")])
        rc._persist_step_checkpoint(ctx)

        # 模拟压缩后只剩最后一条 + 新读了一个
        ctx.tool_results = [_read("/tmp/c.py"), _read("/tmp/d.py")]
        rc._persist_step_checkpoint(ctx)
        got = calls[-1]["files_touched"]
        assert got == ["/tmp/a.py", "/tmp/b.py", "/tmp/c.py", "/tmp/d.py"], got

    def test_split_also_merged(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append(kw))

        ctx = _ctx([_read("/tmp/a.py"), _read("/tmp/b.py")])
        rc._persist_step_checkpoint(ctx)
        ctx.tool_results = []
        rc._persist_step_checkpoint(ctx)
        split = calls[-1]["files_touched_split"]
        assert split["did_read"] == ["/tmp/a.py", "/tmp/b.py"]

    def test_cap_keeps_latest_30(self, monkeypatch):
        calls = []
        monkeypatch.setattr(spawn_mod, "persist_subagent_checkpoint",
                            lambda sid, **kw: calls.append(kw))

        ctx = _ctx([_read(f"/tmp/f{i}.py") for i in range(40)])
        rc._persist_step_checkpoint(ctx)
        got = calls[-1]["files_touched"]
        assert len(got) == 30 and got[0].endswith("f10.py"), got[:2]


class TestPersistMergesNeverShrinks:
    """落盘层就做合并 (2026-10-20 二轮): 任何调用点都不能把断点改短.

    轮末 M6 检查点 (`react_core` 轮末) 绕过 `_persist_step_checkpoint`,
    直接调 `persist_subagent_checkpoint(files_touched=_touched_file_paths(ctx))`。
    压缩把 tool_results 裁空后, 它会把步骤级断点写好的 2 条覆盖成 0 条 ——
    现场实证: `ba597754c94b` 23:10:49 写 2 条, 23:14:02 被杀时读到 0 条。
    """

    def test_second_write_with_empty_keeps_previous(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
        import core.multi_agent_v2.agents.subagent.types as types_mod
        monkeypatch.setattr(types_mod, "_session_manager", None, raising=False)

        from core.multi_agent_v2.agents.subagent.types import (
            AgentProfile, get_session_manager,
        )
        mgr = get_session_manager()
        sess = mgr.create("parent", AgentProfile.ANALYZE, "t")

        spawn_mod.persist_subagent_checkpoint(
            sess.session_id,
            files_touched=["/x/a.py", "/x/b.py"],
            files_touched_split={"did_read": ["/x/a.py", "/x/b.py"], "did_write": []},
        )
        # 轮末 M6: 压缩后现算为空
        spawn_mod.persist_subagent_checkpoint(
            sess.session_id, files_touched=[], files_touched_split={"did_read": [], "did_write": []},
        )
        got = mgr.get(sess.session_id).metadata
        assert got["files_touched"] == ["/x/a.py", "/x/b.py"], "断点被空清单覆盖"
        assert got["files_touched_split"]["did_read"] == ["/x/a.py", "/x/b.py"]

    def test_merge_keeps_order_and_dedupes(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
        import core.multi_agent_v2.agents.subagent.types as types_mod
        monkeypatch.setattr(types_mod, "_session_manager", None, raising=False)

        from core.multi_agent_v2.agents.subagent.types import (
            AgentProfile, get_session_manager,
        )
        mgr = get_session_manager()
        sess = mgr.create("parent", AgentProfile.ANALYZE, "t")

        spawn_mod.persist_subagent_checkpoint(sess.session_id, files_touched=["/a", "/b"])
        spawn_mod.persist_subagent_checkpoint(sess.session_id, files_touched=["/b", "/c"])
        assert mgr.get(sess.session_id).metadata["files_touched"] == ["/a", "/b", "/c"]
