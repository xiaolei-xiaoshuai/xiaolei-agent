"""回归守卫: 折叠便签递归污染 (2026-11-21 ex_a3b376c8 现场)

事故链:
① react_core:6416 把**复合** task_description（折叠块 + <当前任务> 脚手架 +
   尾部指令）直接当 task 传给 save_turn_summary，旧 `task[:40]` 取到的是
   折叠块头 → 便签「## 任务:」段头 = 旧折叠块。
② 下一轮 build_summary_fold_block 读这份便签 → 旧便签全文被抄进新折叠块
   （便签滚雪球）。
③ 第二轮（含验证器重派「继续修复」）重读②的便签 → 上下文又被撑大，
   /switch 压缩白做。
④ 同时 D2: /switch 场景 chat 历史留存的「最近 2 条」是旧任务全文
   （任务包 600+ 行），折叠块尾部逐条 400 字重新注入 → 撑大③的上下文。

修法（turn_summary.py）:
① _normalize_task_key: 任务键/段去重只认 <当前任务> 干净文本（复合串归一），
   已落盘污染段也归一比对 → 原位更新不重复追加；
② build_summary_fold_block 尾部 user 长消息（>200 字）降级成 40 字标签，
   全文留在会话账本（search_history 翻），短句照旧保留。

红线: ① 复合 task → 便签 task 字段/段头绝不含折叠块头;
② 两轮复合 task → 便签不滚雪球（段数稳定、任务键干净）;
③ 已落盘污染段能被干净 task 原位更新（兼容存量脏数据）;
④ 尾部 user 长消息降级为标签（不重新灌全文），短句/助手消息不受影响。
"""

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import turn_summary as ts
from core.memory import run_state as _rs

CLEAN_TASK = "在桌面写一个围棋游戏，要求能落子、吃子、认输，界面要好看"


def _composite_task(fold_block: str) -> str:
    """复刻 react_core:6416 的复合 task_description（D1 污染源）。"""
    return (
        f"{fold_block}\n"
        f"\n<当前任务>\n{CLEAN_TASK}\n</当前任务>\n"
        "（以上 <之前的对话> 已折叠；不要从头重做。需要旧细节时用 "
        "search_history 按关键词查）"
    )


@pytest.fixture
def sid(tmp_path, monkeypatch):
    """把 run_state 的 runs_root 重定向到 tmp, hermetic (不碰生产 ~/.xiaolei)。"""
    _root = tmp_path / "runs"
    monkeypatch.setattr(_rs, "runs_root", lambda: _root)
    return "ex_a3b376c8"


def _js(sid):
    return _rs.run_dir(sid) / "turn_summary" / "turn_summary.json"


def _tasks(sid):
    return json.loads(_js(sid).read_text()).get("tasks") or []


def test_composite_task_key_normalized(sid):
    """① 复合 task（折叠块 + <当前任务>）→ task 字段/段头是干净任务文本，
    绝不含折叠块头。

    生产序对齐：新会话第一轮 task_description 是干净串（便签尚不存在，
    fold 无源）；从第二轮起 task 才是「折叠块 + <当前任务>」复合串。
    所以先 seed 一次干净 save，再跑复合 save。
    """
    ts.save_turn_summary(
        sid, task=CLEAN_TASK,
        final_answer="第一轮完成", exit_reason="in_progress", completed=False)
    fold1 = ts.build_summary_fold_block(
        sid, [{"role": "user", "content": "做点事"}], "做点事")
    assert fold1 is not None
    ts.save_turn_summary(
        sid, task=_composite_task(fold1),
        final_answer="第二轮完成", exit_reason="in_progress", completed=False)
    tasks = _tasks(sid)
    assert len(tasks) == 1
    assert tasks[0]["task"] == CLEAN_TASK[:200], (
        f"复合 task 须归一成 <当前任务> 干净文本, 实际: {tasks[0]['task'][:80]!r}")
    assert "之前的对话" not in tasks[0]["task"]
    # 段头也干净
    block = ts.build_summary_fold_block(
        sid, [{"role": "user", "content": "继续"}], "继续")
    assert block is not None
    seg_hdr = block[block.index("## 任务:"):block.index("\n", block.index("## 任务:"))]
    assert "之前的对话" not in seg_hdr, f"段头不得是折叠块头: {seg_hdr[:60]!r}"
    assert "围棋" in seg_hdr


def test_two_rounds_no_snowball(sid):
    """② 两轮（第二轮 task 里的折叠块已裹进第一轮便签）→ 便签不滚雪球：
    段数稳定、任务键始终干净。"""
    # 第一轮: 干净 save（seed，便签从无到有）
    ts.save_turn_summary(
        sid, task=CLEAN_TASK,
        final_answer="第一轮", exit_reason="in_progress", completed=False)

    # 第二轮: 折叠块裹着第一轮便签（含「## 任务:」段），task 仍是复合串
    fold2 = ts.build_summary_fold_block(
        sid, [{"role": "user", "content": "继续修复"}], "继续修复")
    assert fold2 is not None
    assert "## 任务:" in fold2, "第二轮折叠块应带第一段便签"
    ts.save_turn_summary(
        sid, task=_composite_task(fold2),
        final_answer="第二轮完成", exit_reason="completed_with_answer",
        completed=True)
    tasks = _tasks(sid)
    assert len(tasks) == 1, (
        f"两轮同任务应 1 段 (原位更新), 实际 {len(tasks)} → 便签滚雪球")
    assert tasks[0]["task"] == CLEAN_TASK[:200]
    assert "之前的对话" not in json.dumps(tasks, ensure_ascii=False), (
        "便签任何段不得再裹折叠块全文")


def test_legacy_contaminated_segment_updated_inplace(sid):
    """③ 存量脏数据: 已落盘的污染段（task=复合串）能被干净 task 原位更新，
    不重复追加。"""
    contaminated = (
        "<之前的对话（已折叠，按任务分段）>\n# 本回合摘要...\n"
        "<摘要点之后的新消息>\n你: 旧任务全文……\n</摘要点之后的新消息>\n"
        f"\n<当前任务>\n{CLEAN_TASK}\n</当前任务>\n（以上 <之前的对话> 已折叠）"
    )
    sd = _rs.run_dir(sid) / "turn_summary"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "turn_summary.json").write_text(json.dumps({
        "last_summary_index": 1,
        "tasks": [{
            "task": contaminated,
            "exit_reason": "in_progress", "completed": False,
            "summary": "第一轮（污染态）", "updated_at": "2026-11-21T10:00:00",
        }],
    }, ensure_ascii=False), encoding="utf-8")
    ts.save_turn_summary(
        sid, task=CLEAN_TASK,
        final_answer="第二轮", exit_reason="completed_with_answer",
        completed=True)
    tasks = _tasks(sid)
    assert len(tasks) == 1, f"污染段应原位更新, 实际 {len(tasks)} 段"
    assert tasks[0]["task"] == CLEAN_TASK[:200]
    assert tasks[0]["completed"] is True


def test_tail_user_long_message_demoted(sid):
    """④ D2: 尾部 user 长消息（旧任务全文）降级成 40 字标签，全文不再灌回；
    短句照旧保留。"""
    # 2026-11-21: 每段带唯一序号 —— 长文里 [500:520] 的 probe 才不会撞进
    # 40 字降级标签（周期重复串会让 probe 恰好是标签前缀的子串，误判）
    long_task = "01_sha-puzzle " + " ".join(
        f"行-{i} 文件清单-{i} 验证器-{i} 输出日志-{i}" for i in range(120))
    ts.save_turn_summary(
        sid, task="旧任务跑完", final_answer="已交付",
        exit_reason="completed_with_answer", completed=True)
    block = ts.build_summary_fold_block(
        sid,
        [{"role": "user", "content": long_task},
         {"role": "assistant", "content": "收到"},
         {"role": "user", "content": "继续"}],
        "继续")
    assert block is not None
    tail = block[block.index("<摘要点之后的新消息>"):]
    # 长消息降级: 有标签提示, 且 500 字以后的特征串不在块里
    assert "降级为标签" in tail, "user 长消息须降级为标签"
    probe = long_task[500:520]
    assert probe not in block, "旧任务全文不得被重新灌进折叠块"
    # 短句照旧
    assert "你: 继续" in tail
    # 助手消息不受降级影响（正常 400 字截断语义保留）
    assert "助手: 收到" in tail


def test_tail_assistant_long_message_not_demoted(sid):
    """助手长消息（如交付物清单）仍按 400 字截断保留，不误伤。"""
    ts.save_turn_summary(
        sid, task="旧任务跑完", final_answer="已交付",
        exit_reason="completed_with_answer", completed=True)
    block = ts.build_summary_fold_block(
        sid,
        [{"role": "assistant", "content": "已生成 " + "文件A " * 200},
         {"role": "user", "content": "继续"}],
        "继续")
    assert block is not None
    tail = block[block.index("<摘要点之后的新消息>"):]
    assert "降级为标签" not in tail, "助手消息不得被降级"
    assert "已生成 文件A" in tail


def test_normalize_task_key_direct():
    """_normalize_task_key 单元行为: 脚手架/无脚手架污染/普通串。"""
    n = ts._normalize_task_key
    # ① 脚手架串 → 取 <当前任务> 内
    comp = "折叠块头……\n<当前任务>\n围棋游戏\n</当前任务>\n（以上…已折叠）"
    assert n(comp) == "围棋游戏"
    # ② 无脚手架、以折叠头开头的旧脏串 → 剥块后留干净尾段
    dirty = ("<之前的对话（已折叠）>\n# 本回合摘要\n……\n</之前的对话>\n"
             "（以上 <之前的对话> 已折叠；不要从头重做。）\n"
             "在桌面写一个八数码游戏")
    out = n(dirty)
    assert "之前的对话" not in out and "八数码" in out
    # ③ 普通串 → 原样截断
    assert n("短任务") == "短任务"
    assert n(None) == "(未知)"
    # ④ 旧措辞折叠块（尾部指令里内嵌字面 <当前任务>）→ 行首锚不误吃指令里那个
    legacy_fold = (
        "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "## 任务: 旧任务\n已完成 ✅\n"
        "</之前的对话>\n"
        "（以上 <之前的对话> 已按摘要点折叠：摘要点之前的旧任务已降级为事实描述；"
        "当前任务以下方的 <当前任务> 为准，指代宾语绑定摘要点之后的最近一次活跃项目。）\n"
        "\n<当前任务>\n围棋\n</当前任务>"
    )
    assert n(legacy_fold) == "围棋"
