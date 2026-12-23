"""回归守卫：LoopManager 阶段分配（Stage allocation）与系统提示词回填。

覆盖：
1. 同一阶段内全部任务 done 后自动推进到下一阶段（current_stage 递增，
   completed_stages 追加）；越过空阶段；全部阶段完成后 current_stage
   上钳到 total_stages，不再无限递增。
2. 仅当前阶段且其依赖阶段均已完成的任务可执行（_stage_runnable）；
   跨阶段或依赖未完成的任务不执行。
3. 任务执行结果累积到所属阶段的 stage_results（written_files / final_answer /
   tasks），提取的写入/编辑路径与 loop_handler._extract_written_files 口径一致。
4. _build_stage_context_block：第 1 阶段且无已完成阶段时返回 ""；
   之后返回含当前/总阶段、已完成阶段、上一阶段产出（写入文件、
   最终答复、各任务结果）的回填块。
5. get_status / run_iteration 返回 current_stage、completed_stages、total_stages。
6. run_iteration 的阶段感知：只对本阶段可运行任务调用 run_react_fn；
   本阶段全 done 后进入下一阶段，下一阶段任务才轮到执行。
   （推进发生在每轮开始，见 run_iteration 行 508。）

全部用 MagicMock 模拟 run_react_fn，不依赖真 LLM、不写真账本、不联网。
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from core.multi_agent_v2.agents.loop_manager import LoopManager


def _make_manager(stage_desc_by_index):
    """建一个循环：stage_desc_by_index[i] 为第 i 个任务所属阶段。

    所有任务先由 start_loop 放 stage=1，再按 stage_desc_by_index 覆写。
    阶段 >1 的任务依赖其前一阶段（depends_on=[stage-1]），同阶段任务互不依赖。
    """
    m = LoopManager(user_id="u", session_id="s")
    tasks = [f"任务 {i}" for i in range(len(stage_desc_by_index))]
    m.start_loop(tasks, [], max_iterations=10)
    for i, stage in enumerate(stage_desc_by_index):
        stage = int(stage)
        m.tasks[i]["stage"] = stage
        if stage > 1:
            m.tasks[i]["depends_on"] = [stage - 1]
    return m


# ---------------------------------------------------------------------------
# 1. 阶段元信息：_total_stages / get_status
# ---------------------------------------------------------------------------

def test_get_status_exposes_stage_fields():
    """get_status 返回 current_stage / completed_stages / total_stages。"""
    m = _make_manager([1, 1, 2, 3])
    status = m.get_status()
    assert status["current_stage"] == 1
    assert status["completed_stages"] == []
    assert status["total_stages"] == 3


def test_total_stages_defaults_to_one_when_no_tasks():
    """无任务时 _total_stages 返回 1。"""
    m = LoopManager(user_id="u", session_id="s")
    m.start_loop([], [], max_iterations=3)
    assert m._total_stages() == 1


# ---------------------------------------------------------------------------
# 2. _stage_runnable：仅当前阶段 + 依赖阶段均完成才可执行
# ---------------------------------------------------------------------------

def test_stage_runnable_only_current_stage():
    """非当前阶段的任务不可执行；同阶段任务可执行（无跨阶段依赖）。"""
    m = _make_manager([1, 1, 2])
    assert m._stage_runnable(m.tasks[0]) is True   # stage 1 = current
    assert m._stage_runnable(m.tasks[1]) is True   # stage 1 = current，同阶段互不依赖
    assert m._stage_runnable(m.tasks[2]) is False  # stage 2 != current 1


def test_stage_runnable_blocks_on_unfinished_dependency():
    """依赖阶段未完成时，即使到了该阶段编号也不可执行。"""
    m = _make_manager([1, 2])
    m.current_stage = 2
    # 阶段 1 尚未完成（completed_stages 为空）→ 阶段 2 任务因 depends_on=[1] 被拒
    assert m._stage_runnable(m.tasks[1]) is False
    m.completed_stages.append(1)
    assert m._stage_runnable(m.tasks[1]) is True


# ---------------------------------------------------------------------------
# 3. _advance_stage_if_ready：推进、越过空阶段、上钳
# ---------------------------------------------------------------------------

def test_advance_stage_when_current_stage_all_done():
    """当前阶段全部 done → 完成标记追加，current_stage +1。"""
    m = _make_manager([1, 1, 2])
    m.tasks[0]["done"] = True
    m.tasks[1]["done"] = True
    m._advance_stage_if_ready()
    assert m.completed_stages == [1]
    assert m.current_stage == 2


def test_advance_stage_skips_empty_stage():
    """当前阶段无任务时越过该阶段（但不越过 total）。"""
    m = _make_manager([1, 3])   # 阶段 2 空
    m.tasks[0]["done"] = True
    m._advance_stage_if_ready()
    assert m.completed_stages == [1]
    assert m.current_stage == 3


def test_advance_stage_all_done_ends_at_total():
    """全部阶段完成后 current_stage == total，不越界（无死循环）。"""
    m = _make_manager([1, 2])
    m.tasks[0]["done"] = True
    m.tasks[1]["done"] = True
    m._advance_stage_if_ready()
    assert m.completed_stages == [1, 2]
    assert m.current_stage == 2  # == total，不超


# ---------------------------------------------------------------------------
# 4. _accumulate_stage_result：按阶段累积产出 + 路径提取口径
# ---------------------------------------------------------------------------

def _tool_result_written(path: str) -> dict:
    return {"success": True, "result": {"data": f"✅ 已写入文件: {path}"}}


def _tool_result_edited(path: str) -> dict:
    return {"ok": True, "data": f"✅ 编辑完成: {path}"}


def test_accumulate_stage_result_per_stage():
    """结果累积到所属阶段；不同阶段互不污染。"""
    m = _make_manager([1, 2])
    r1 = {"success": True, "answer": "阶段一答复",
          "tool_results": [_tool_result_written("/a/x.py")]}
    r2 = {"success": True, "answer": "阶段二答复",
          "tool_results": [_tool_result_edited("/b/y.py")]}
    m._accumulate_stage_result(m.tasks[0], r1)
    m._accumulate_stage_result(m.tasks[1], r2)
    assert m.stage_results[1]["written_files"] == ["/a/x.py"]
    assert m.stage_results[1]["final_answer"] == "阶段一答复"
    assert m.stage_results[2]["written_files"] == ["/b/y.py"]
    assert m.stage_results[2]["final_answer"] == "阶段二答复"


def test_accumulate_stage_result_ignores_failed_tool_and_none_result():
    """tool 失败或 result 为 None 时不提取路径；result 为 None 时直接返回。"""
    m = _make_manager([1])
    m._accumulate_stage_result(m.tasks[0], None)  # 直接返回，不抛
    r = {"success": True, "tool_results": [
        {"success": False, "result": {"data": "✅ 已写入文件: /c/z.py"}},  # 失败，应忽略
        {"ok": True, "data": "✅ 编辑完成: /c/ok.py"},                      # 成功，应提取
    ]}
    m._accumulate_stage_result(m.tasks[0], r)
    assert m.stage_results[1]["written_files"] == ["/c/ok.py"]


def test_accumulate_stage_result_dedupes_paths():
    """同一阶段重复写入的路径只保留一份。"""
    m = _make_manager([1])
    r = {"success": True, "tool_results": [
        _tool_result_written("/a/x.py"),
        _tool_result_written("/a/x.py"),  # 重复
    ]}
    m._accumulate_stage_result(m.tasks[0], r)
    m._accumulate_stage_result(m.tasks[0], r)  # 再来一轮
    assert m.stage_results[1]["written_files"] == ["/a/x.py"]


# ---------------------------------------------------------------------------
# 5. _build_stage_context_block：第 1 阶段空；之后有回填块
# ---------------------------------------------------------------------------

def test_build_stage_context_block_empty_for_first_stage():
    """第 1 阶段且无已完成阶段时返回 ""，保持提示词原貌。"""
    m = _make_manager([1, 1])
    assert m._build_stage_context_block() == ""


def test_build_stage_context_block_has_stage_info_and_prev_output():
    """进入第 2 阶段后，回填块含当前/总阶段、已完成阶段、上一阶段产出。"""
    m = _make_manager([1, 2])
    m.current_stage = 2
    m.completed_stages = [1]
    m.stage_results[1] = {
        "tasks": [
            {"desc": "写配置", "stage": 1, "done": True, "answer": "配置已写出", "success": True},
        ],
        "written_files": ["/etc/app.conf"],
        "final_answer": "阶段一已完成",
    }
    block = m._build_stage_context_block()
    assert "【阶段上下文（系统提示词回填）】" in block
    assert "当前阶段：2 / 2" in block
    assert "已完成阶段：1" in block
    assert "上一阶段（第 1 阶段）产出：" in block
    assert "写入文件：" in block and "/etc/app.conf" in block
    # 2026-12-13: 标签改为"上一阶段最终答复（仅供参考，非你的任务）"，避免 agent
    # 把长答复误读成当前任务描述（现场 dd4371a3）
    assert "上一阶段最终答复（仅供参考，非你的任务）：阶段一已完成" in block
    assert "写配置" in block and "成功" in block


# ---------------------------------------------------------------------------
# 6. run_iteration 阶段感知集成：本阶段全 done 后下一阶段任务才执行
# ---------------------------------------------------------------------------

def test_run_iteration_runs_only_current_stage_then_advances():
    """两阶段：第一轮只执行阶段 1 任务；第二轮才执行阶段 2 任务。

    推进发生在每轮开始（run_iteration 行 508），故第一轮末 current_stage
    仍为 1，第二轮开始前推进到 2，再执行阶段 2 任务。
    """
    m = _make_manager([1, 2])
    calls = []

    def fake_run_react(desc):
        calls.append(desc)
        return {"success": True, "answer": f"done:{desc}", "tool_results": []}

    out1 = asyncio.run(m.run_iteration(fake_run_react))
    # 第一轮：只执行阶段 1 的任务（任务 0）；轮末推进把阶段 1 标完并进入阶段 2
    assert calls == ["任务 0"]
    assert m.tasks[0]["done"] is True
    assert m.tasks[1]["done"] is False
    assert m.current_stage == 2
    assert m.completed_stages == [1]
    assert out1["current_stage"] == 2
    assert out1["completed_stages"] == [1]
    assert out1["total_stages"] == 2
    assert out1["all_done"] is False

    out2 = asyncio.run(m.run_iteration(fake_run_react))
    # 第二轮：开始时阶段 2 尚未完成（无需再推进），再执行阶段 2 的任务（任务 1）；
    # 且 stage-1 产出被回填进 stage-2 任务的提示词（验证回填）
    assert len(calls) == 2
    assert calls[0] == "任务 0"
    # 2026-12-13: 当前任务放最前并带【本阶段任务】标签，回填块放后面（边界清晰，
    # 不再让上一阶段长答复黏在任务描述前）。任务不再是字符串结尾。
    assert calls[1].startswith("【本阶段任务】任务 1")
    assert "【阶段上下文（系统提示词回填）】" in calls[1]
    assert "已完成阶段：1" in calls[1]
    assert m.tasks[1]["done"] is True
    assert m.completed_stages == [1, 2]
    assert m.current_stage == 2


def test_next_stage_task_not_polluted_by_prev_answer():
    """2026-12-13 现场 dd4371a3: 上一阶段长答复含"Temporal 实现..."字样，
    若直接黏在下一阶段任务"实现带任务队列+状态机的Python脚本"前，agent 会误读
    为"任务描述被截断"而停下问用户。守卫：当前任务必须完整、在最前、带标签，
    且上一阶段答复明确标为"仅供参考，非你的任务"、长度受限。
    """
    m = LoopManager("u1", "s1")
    m.start_loop(["调研并写报告"], [], max_iterations=10)
    m.add_task("实现带任务队列+状态机的Python脚本", stage=2, depends_on=[1])
    # 模拟阶段1产出: 长答复含会污染任务的字样
    m.current_stage = 2
    m.completed_stages = [1]
    m.stage_results = {
        1: {
            "tasks": [{"desc": "调研并写报告", "stage": 1, "done": True,
                       "answer": "报告已完成，Temporal 实现带事件历史...", "success": True}],
            "written_files": [],
            "final_answer": "报告已完成并通过验收。Temporal 实现事件历史，LangGraph checkpoint，共八章内容详细展开……" * 3,
        }
    }
    calls = []

    def fake_run_react(desc):
        calls.append(desc)
        return {"success": True, "answer": "ok", "tool_results": []}

    asyncio.run(m.run_iteration(fake_run_react))
    td = calls[0]
    # 当前任务在开头、完整、带标签
    assert td.startswith("【本阶段任务】实现带任务队列+状态机的Python脚本")
    # 上一阶段答复被明确标为背景、且截断到 200 字内
    assert "上一阶段最终答复（仅供参考，非你的任务）" in td
    fa_line = [l for l in td.splitlines() if "上一阶段最终答复" in l][0]
    assert len(fa_line) <= 220  # 标签 + 200 字截断
    # 关键：任务描述后紧跟的是分隔空行，不是上一阶段的"Temporal 实现"文字
    assert "【本阶段任务】实现带任务队列+状态机的Python脚本\n\n" in td


def test_run_iteration_returns_stage_fields_even_single_stage():
    """单阶段循环的 run_iteration 返回也带 current_stage/completed_stages/total_stages。"""
    m = _make_manager([1, 1])
    out = asyncio.run(m.run_iteration(lambda desc: {"success": True, "answer": "x", "tool_results": []}))
    assert out["current_stage"] == 1
    assert out["completed_stages"] == [1]
    assert out["total_stages"] == 1
