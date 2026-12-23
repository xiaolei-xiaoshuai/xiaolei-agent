"""方案④ 回归守卫: fork_turns 档位继承 (none / all / N)。

验收点:
1. "none" — 不注入任何父上下文 (含旧全局状态时也为空串)。
2. "all"  — 与现状 **byte 级一致**: 与无参数调用的 _build_parent_context()
   结果逐字节相同 (关键验收点!), 且旧 500/1000/2000 截断行为保留。
3. "N"    — tool_results 只取最近 N 轮 ([tool]: 行首轮次标记); 无轮次结构时
   按非空行退化; 行数不足 N 时全量; N<=0 无效档位退化为 all。
4. 档位常量单一来源: 定义在 .types, spawn 重新导出 (两处是同一对象, 不散字面量)。
5. task() 签名透传 fork_turns; orchestrate 不含该参数 (依赖结果注入另有机制)。
6. task 工具描述含档位说明。

hermetic: 只用 monkeypatch 设模块级 _parent_state, 不写生产目录。
"""
import pytest

from core.multi_agent_v2.agents.subagent import spawn as spawn_mod

# ── 测试用父状态: 模拟 react_core set_parent_state 的真实数据形态 ──
# 轮次摘要每行一个工具轮次: '[<tool>]: <result 前200字>' (见 react_core 调用点)
_PARENT_TASK = "主代理任务: 分析 A 项目全部模块"
_PARENT_CONVERSATION = "\n".join(f"轮{c} 对话行" for c in range(1, 200))
_PARENT_TOOL_RESULTS = "\n".join(
    f"[read_file]: 第{i}轮结果内容" for i in range(1, 50)
)
_PARENT_ARTIFACTS = "/tmp/artifacts_dir"


def _set_parent_state():
    spawn_mod._parent_state = {
        "task": _PARENT_TASK,
        "conversation": _PARENT_CONVERSATION,
        "tool_results": _PARENT_TOOL_RESULTS,
        "artifacts_dir": _PARENT_ARTIFACTS,
    }


def _clear_parent_state():
    spawn_mod._parent_state = {}


@pytest.fixture(autouse=True)
def _isolate_parent_state():
    """模块级全局 _parent_state 隔离 — 防跨用例污染 (同 subagent_parent_state_isolation 约定)。"""
    _clear_parent_state()
    yield
    _clear_parent_state()


class TestNoneGear:
    def test_none_returns_empty(self):
        _set_parent_state()
        assert spawn_mod._build_parent_context("none") == ""

    def test_none_ignores_stale_state(self):
        """none 档完全不读父状态 — 旧任务文本也不会泄漏。"""
        spawn_mod._parent_state = {
            "task": "上一个任务的旧文本", "conversation": "", "tool_results": "", "artifacts_dir": "",
        }
        assert spawn_mod._build_parent_context("none") == ""


class TestAllGear:
    def test_all_default_is_same_object(self):
        """默认参数就是 "all" 常量 — 向后兼容。"""
        import inspect
        from core.multi_agent_v2.agents.subagent import types as spawn_types
        sig = inspect.signature(spawn_mod._build_parent_context)
        assert sig.parameters["fork_turns"].default == "all"
        assert spawn_mod.FORK_TURNS_DEFAULT == "all"
        assert "all" in spawn_mod.FORK_TURNS_GEARS and "none" in spawn_mod.FORK_TURNS_GEARS

    def test_constants_single_source_in_types(self):
        """档位常量单一来源: types 定义, spawn 重新导出 (同一对象, 非拷贝)。"""
        from core.multi_agent_v2.agents.subagent import types as spawn_types
        assert spawn_mod.FORK_TURNS_DEFAULT is spawn_types.FORK_TURNS_DEFAULT
        assert spawn_mod.FORK_TURNS_GEARS is spawn_types.FORK_TURNS_GEARS
        assert spawn_mod._FORK_TASK_CAP is spawn_types._FORK_TASK_CAP
        assert spawn_mod._FORK_CONVERSATION_CAP is spawn_types._FORK_CONVERSATION_CAP
        assert spawn_mod._FORK_TOOL_RESULTS_CAP is spawn_types._FORK_TOOL_RESULTS_CAP

    def test_all_byte_identical_to_legacy_call(self):
        """关键验收: all 与无参 (现状) 调用 byte 级一致。"""
        _set_parent_state()
        legacy = spawn_mod._build_parent_context()          # 现状 (无参数)
        all_gear = spawn_mod._build_parent_context("all")
        assert all_gear == legacy
        assert all_gear.encode("utf-8") == legacy.encode("utf-8")
        # 现状内容锚定: 截断值来自常量单一来源
        assert spawn_mod._FORK_TASK_CAP == 500
        assert spawn_mod._FORK_CONVERSATION_CAP == 1000
        assert spawn_mod._FORK_TOOL_RESULTS_CAP == 2000
        assert f"{_PARENT_TASK}" in all_gear                 # task 全量 (< 500)
        assert len(_PARENT_CONVERSATION[:1000]) > 0
        assert _PARENT_CONVERSATION[:1000] in all_gear       # conversation[:1000]
        assert _PARENT_ARTIFACTS in all_gear

    def test_all_caps_truncate_long_fields(self):
        """超长字段按 500/1000/2000 上限截断 — 与现状截断语义一致。"""
        spawn_mod._parent_state = {
            "task": "T" * 800,
            "conversation": "C" * 3000,
            "tool_results": "R" * 5000,
            "artifacts_dir": "",
        }
        ctx = spawn_mod._build_parent_context("all")
        assert "T" * 500 in ctx and "T" * 501 not in ctx
        assert "C" * 1000 in ctx and "C" * 1001 not in ctx
        assert "R" * 2000 in ctx and "R" * 2001 not in ctx

    def test_all_empty_state_returns_empty(self):
        _clear_parent_state()
        assert spawn_mod._build_parent_context("all") == ""


class TestNGear:
    def test_n_truncates_to_last_n_turns(self):
        """N 档: 有轮次结构时取最近 N 个 '[tool]:' 轮次行。"""
        _set_parent_state()
        ctx = spawn_mod._build_parent_context("3")
        assert "[read_file]: 第49轮结果内容" in ctx
        assert "[read_file]: 第48轮结果内容" in ctx
        assert "[read_file]: 第47轮结果内容" in ctx
        assert "[read_file]: 第46轮结果内容" not in ctx    # 更早的轮次被丢弃
        # task / artifacts 保留
        assert _PARENT_TASK in ctx and _PARENT_ARTIFACTS in ctx

    def test_n_small_becomes_empty_tool_results(self):
        """N=0 数字 → 无效档位, 退化 all (不产生空 tool_results)。"""
        _set_parent_state()
        assert spawn_mod._build_parent_context("0") == spawn_mod._build_parent_context("all")

    def test_n_no_turn_structure_falls_back_to_lines(self):
        """无轮次结构 (纯文本) → 按非空行取最后 N 段。"""
        spawn_mod._parent_state = {
            "task": "任务X", "conversation": "",
            "tool_results": "\n".join(f"段落{v}" for v in range(1, 11)),
            "artifacts_dir": "",
        }
        ctx = spawn_mod._build_parent_context("2")
        assert "段落10" in ctx and "段落9" in ctx
        assert "段落8" not in ctx

    def test_n_exceeds_line_count_keeps_all(self):
        """行数不足 N → 全量保留 (不炸)。"""
        spawn_mod._parent_state = {
            "task": "任务Y", "conversation": "",
            "tool_results": "[read_file]: 只有1轮\n[write_file]: 还有1轮",
            "artifacts_dir": "",
        }
        ctx = spawn_mod._build_parent_context("99")
        assert "[read_file]: 只有1轮" in ctx and "[write_file]: 还有1轮" in ctx

    def test_unknown_gear_falls_back_to_all(self):
        """未知档位 → WARNING + 退化 all (勿静默改变行为)。"""
        _set_parent_state()
        assert spawn_mod._build_parent_context("banana") == spawn_mod._build_parent_context("all")
        assert spawn_mod._build_parent_context(" 3 ") == spawn_mod._build_parent_context("3")


class TestSegmentHelper:
    def test_multi_line_result_stays_with_its_turn(self):
        """一轮里多行结果 (后续行无标记) 挂在同一轮次内, 不单独计数。"""
        text = "[read_file]: 第1轮\n  续行内容\n[write_file]: 第2轮"
        out = spawn_mod._fork_turns_last_n_segments(text, 1)
        assert out == "[write_file]: 第2轮"
        out2 = spawn_mod._fork_turns_last_n_segments(text, 2)
        assert out2 == text


class TestTaskSignatureWiring:
    def test_task_default_fork_turns_is_all(self):
        import inspect
        sig = inspect.signature(spawn_mod.task)
        assert "fork_turns" in sig.parameters
        assert sig.parameters["fork_turns"].default == "all"
        sig_spawn = inspect.signature(spawn_mod.spawn_subagent)
        assert "fork_turns" in sig_spawn.parameters
        assert sig_spawn.parameters["fork_turns"].default == "all"

    def test_orchestrate_has_no_fork_turns(self):
        """orchestrate 依赖结果注入另有机制 (前置任务结果压缩), 不混 fork_turns。"""
        import inspect
        assert "fork_turns" not in inspect.signature(spawn_mod.orchestrate).parameters
        assert "fork_turns" not in inspect.signature(spawn_mod.orchestrate_subagents).parameters


class TestTaskToolDocs:
    def test_task_tool_description_documents_gears(self):
        """task.txt 工具描述含档位说明 (none/all/N 语义与何时用)。"""
        from core.multi_agent_v2.prompts import get_builder
        desc = get_builder().get_tool_desc("task")
        assert "fork_turns" in desc
        assert "none" in desc and "all" in desc
        assert "最近 N 轮" in desc or "最近 N" in desc

    def test_task_tool_schema_exposes_fork_turns(self):
        """ToolDefinition parameters 暴露 fork_turns (LLM 可传)。"""
        from core.multi_agent_v2.agents.subagent.tool_handler import get_task_tool_def
        td = get_task_tool_def()
        assert "fork_turns" in td.parameters["properties"]
        assert "fork_turns" not in td.parameters["required"]  # 可选, 默认 all
        orch_td = None
        from core.multi_agent_v2.agents.subagent.tool_handler import get_orchestrate_tool_def
        orch_td = get_orchestrate_tool_def()
        assert "fork_turns" not in orch_td.parameters["properties"]
