"""回归守卫 (2026-11-20 用户现场: 切会话后发新任务被旧任务劫持)

根因 (会话 ex_87e7fb5e 现场, 2026-11-20):
  /switch 切进旧会话 (之前跑过"写 hello_dag_monitor.py") → 发新任务
  "在桌面上写一个GitHub的热搜报告吧。使用github-mcp这个工具" →
  任务包 = 新请求 + _prior_conversation_block(旧任务全文) →
  goal_store.load_unfinished_goal(任务包) 命中**包含匹配**
  (saved_norm 是 td_norm 的子串, 且两侧 ≥ 12 字) →
  ctx.task_description 被改写成旧任务续跑指令 → 模型去跑 hello_dag, 不跑 GitHub 热搜。

用户拍板修法 (两条一起):
  ① 切会话后历史压缩: handle_switch 切进去后把 chat_history 压成
     checkpoint 摘要 (2026-12-01 升级为 OpenCode 式分节, 原为
     "上次任务 X (已完成/未完成)" 一句), 不再把旧任务全文塞进任务包
     —— goal_store 匹配找不到钥匙了。
  ② 恢复判断收紧: goal_store 的**包含匹配**加两条:
     - 只认短 td (≤ 20 字) 做包含匹配, 长任务 (≥ 21 字) 只有精确相等才放行
       (防"旧任务全文被回灌进新任务"导致的子串误命中);
     - 匹配前剥掉脚手架块 (<之前的对话>/<任务接续>/execution_flow),
       只用用户真实请求文本做匹配。

本文件锁:
  ② goal_store 收紧 — R1 长 td 包含匹配被拦 / R2 脚手架剥除 / R3 精确相等仍放行 /
     G1 短 td 包含匹配仍放行 / G2 路径兜底不变;
     + G3 生产包裹里的裸"继续"仍续跑 (旧实现连 <当前任务> 内容也剥, 把 is_resume 顶废)。
  ① 切会话历史压缩 — 长历史压成 OpenCode 式 checkpoint 分节摘要 (2026-12-01 升级,
     原为"上次任务 X (已完成/未完成)"一句) + 最近 2 条人话,
     旧任务全文不进模型 (goal_store 钥匙已拔); 短历史原样保留。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents import goal_store


@pytest.fixture
def goals_dir(tmp_path, monkeypatch):
    d = tmp_path / "goals"
    d.mkdir()
    monkeypatch.setattr(goal_store, "GOALS_DIR", str(d))
    return d


def _save(task: str, exit_reason: str = "round_limit"):
    goal_store.save_unfinished_goal({
        "task": task,
        "exit_reason": exit_reason,
        "rounds_done": 3,
        "max_rounds": 10,
        "files_written": [],
    })


def _load(td: str):
    return goal_store.load_unfinished_goal(td)


class TestLongTaskContainmentBlocked:
    """R1: 长任务 (≥ 21 字) 不做包含匹配, 防旧任务全文被回灌进新任务包误命中。"""

    def test_r1_long_containment_blocked(self, goals_dir):
        # 旧 goal: 30 字任务
        _save("请创建一个简单的 Python 脚本, 功能是打印 Hello, DAG Monitor Test!")
        # 新 td: 35 字, 旧任务全文被 _prior_conversation_block 塞在里面
        td = (
            "在桌面上写一个GitHub的热搜报告吧。使用github-mcp这个工具\n\n"
            "<之前的对话>\n助手: 请创建一个简单的 Python 脚本, 功能是打印 Hello, DAG Monitor Test!\n</之前的对话>"
        )
        got = _load(td)
        # 包含匹配 (旧 goal 全文是新 td 的子串) 不该命中 —— 新 td 是真实新任务
        assert got is None, (
            f"长任务包含匹配被拦, 实际命中: {str(got.get('task', ''))[:40] if got else ''}"
        )

    def test_r1b_long_exact_equal_still_passes(self, goals_dir):
        """R3/G2 对照: 长 td 与旧 goal 归一后精确相等 → 仍放行 (用户复述同一任务)。"""
        _save("分析百度热搜数据并在桌面生成完整分析报告文件")
        got = _load("分析百度热搜数据 并在桌面 生成完整分析报告文件")
        assert got is not None, "归一后相等的换措辞复述必须仍命中"


class TestScaffoldingStripped:
    """R2: 匹配前剥掉 <之前的对话>/<任务接续> 脚手架块, 只用用户真实请求。"""

    def test_r2_scaffold_block_stripped(self, goals_dir):
        _save("写 hello_dag_monitor.py 脚本")
        # 任务包被 _task_description_with_prior 包裹, 真实请求只是其中一小段
        td = (
            "<之前的对话>\n你: 上次交付了什么\n助手: 已写完 hello_dag_monitor.py\n</之前的对话>\n\n"
            "<当前任务>\n在桌面上写一个GitHub的热搜报告吧。使用github-mcp这个工具\n</当前任务>"
        )
        got = _load(td)
        # 剥脚手架后 td ≈ "在桌面上写一个GitHub的热搜报告吧。使用github-mcp这个工具" (30+ 字),
        # 与旧 goal "写 hello_dag_monitor.py 脚本" 既不相等也不包含 → 不命中
        assert got is None, (
            f"脚手架剥除后真实请求不命中旧 goal, 实际: {str(got.get('task', ''))[:40] if got else ''}"
        )


class TestShortTaskContainmentStillWorks:
    """G1: 短 td (≤ 20 字) 包含匹配仍放行 (不破坏既有续跑 UX)。"""

    def test_g1_short_containment_passes(self, goals_dir):
        _save("完善游戏引擎的移动与碰撞逻辑设计")
        got = _load("继续完善游戏引擎")
        assert got is not None, "短任务包含匹配 (resume 词分支) 仍放行"

    def test_g2_path_fallback_unchanged(self, goals_dir):
        """G2: 路径兜底 (同项目 + 内容词重叠) 不受本次改动影响。"""
        _save("/Users/x/Desktop/proj的接口层完善设计")
        got = _load("/Users/x/Desktop/proj的接口重构")
        assert got is not None, "路径兜底 (同项目 + 内容词重叠) 必须仍命中"


def _wrap_current(request: str) -> str:
    """模拟 _task_description_with_prior 的生产包裹: prior 块 + <当前任务> + 尾部提示。"""
    return (
        "<之前的对话>\n助手: 已生成热搜报告\n</之前的对话>\n\n"
        f"<当前任务>\n{request}\n</当前任务>\n"
        "（以上 <当前任务> 才是本次要执行的事；<之前的对话> 只用于理解指代。）"
    )


class TestCurrentTaskContentPreserved:
    """回归修复 (2026-11-20): <当前任务> 只剥包裹/噪音, 保留内容。

    旧实现连 <当前任务> 内容也剥掉 → 切会话后裸"继续"被生产流程包进
    <当前任务> 后内容丢失 → is_resume 分支永不触发, 违背用户拍板"显式说'继续'
    才触发续跑"。本组锁: 包裹里的"继续"仍命中; 包裹里的全新任务仍不命中。
    """

    def test_g3_wrapped_bare_continue_resumes(self, goals_dir):
        _save("分析百度热搜数据并在桌面生成完整分析报告文件")
        got = _load(_wrap_current("继续"))
        assert got is not None, "生产包裹里的裸'继续'必须仍能续跑 (is_resume 分支)"

    def test_g3b_wrapped_plain_continue_resumes(self, goals_dir):
        _save("分析百度热搜数据并在桌面生成完整分析报告文件")
        got = _load("继续")
        assert got is not None, "无包裹的裸'继续'续跑语义不变 (G1 对照)"

    def test_wrapped_new_task_not_hijacked(self, goals_dir):
        """包裹里的全新任务 (非续做词) 不得命中旧 goal。"""
        _save("写 hello_dag_monitor.py 脚本")
        got = _load(_wrap_current("在桌面上写一个GitHub的热搜报告吧。使用github-mcp这个工具"))
        assert got is None, "包裹里是全新任务时不命中旧 goal"


class TestSwitchedHistoryCompression:
    """① 切会话后历史压缩: _compress_switched_session_history 把长历史压成
    OpenCode 式 checkpoint 分节摘要 (2026-12-01 升级, 原为「上次任务 X (已完成/未完成)」一句)
    + 最近 2 条人话, 旧任务全文不进模型。"""

    def _fn(self):
        from cli.handlers.session_handler import _compress_switched_session_history
        return _compress_switched_session_history

    def test_long_history_compressed_to_summary_plus_tail(self):
        fn = self._fn()
        hist = [
            {"role": "user", "content": "请创建一个简单的 Python 脚本并写说明 " + "x" * 400},
            {"role": "assistant", "content": "已写完并验证 " + "y" * 200},
            {"role": "user", "content": "你上次交付了什么"},
            {"role": "assistant", "content": "交付了 hello_dag_monitor.py"},
        ]
        out = fn(hist, status="interrupted", task="写 hello_dag_monitor.py 脚本")
        assert len(out) == 3, f"压缩后应为 1 摘要 + 2 尾部, 实际 {len(out)}: {out}"
        assert "上次任务" in out[0]["content"] and "未完成" in out[0]["content"]
        joined = " ".join(m["content"] for m in out)
        assert "x" * 400 not in joined and "y" * 200 not in joined, "旧全文泄漏进模型"

    def test_checkpoint_sections_structure(self):
        """2026-12-01 迁移: 摘要行升级为 OpenCode 式 checkpoint 分节 (确定性, 不调 LLM)。
        适用分节全在, 不适用分节 (需求/决定/相关文件) 按 OpenCode 模板规则省略。"""
        fn = self._fn()
        hist = [
            {"role": "user", "content": "请创建一个简单的 Python 脚本并写说明 " + "x" * 400},
            {"role": "assistant", "content": "已写完并验证 " + "y" * 200},
            {"role": "user", "content": "你上次交付了什么"},
            {"role": "assistant", "content": "交付了 hello_dag_monitor.py"},
        ]
        out = fn(hist, status="interrupted", task="写 hello_dag_monitor.py 脚本")
        c = out[0]["content"]
        for sec in ("## 之前的会话 checkpoint", "### 目标", "### 工作进度", "### 下一步", "### 重要上下文"):
            assert sec in c, f"缺分节 {sec!r}: {c}"
        # 未完成态: 下一步给「继续/接着上次」续跑指引, 且带 search_history 查账本指针
        assert "继续" in c and "接着上次" in c and "search_history" in c, c
        # 标签 ≤40 字, 旧任务全文绝不进摘要行
        assert "写 hello_dag_monitor.py 脚本" in c
        assert "x" * 400 not in c and "y" * 200 not in c, "旧全文泄漏进 checkpoint"

    def test_completed_checkpoint_next_move_none(self):
        """已完成态: 下一步 (无), 不给续跑指引。"""
        fn = self._fn()
        hist = [
            {"role": "user", "content": "写一个贪吃蛇游戏 " + "a" * 300},
            {"role": "assistant", "content": "已完成贪吃蛇 " + "b" * 300},
            {"role": "user", "content": "再加点音效"},
            {"role": "assistant", "content": "音效已加"},
        ]
        out = fn(hist, status="complete", task="贪吃蛇游戏")
        c = out[0]["content"]
        assert "已完成" in c and "(无)" in c, c
        assert "接着上次" not in c, "已完成态不该给续跑指引"

    def test_completed_state_label(self):
        fn = self._fn()
        hist = [
            {"role": "user", "content": "写一个贪吃蛇游戏 " + "a" * 300},
            {"role": "assistant", "content": "已完成贪吃蛇 " + "b" * 300},
            {"role": "user", "content": "再加点音效"},
            {"role": "assistant", "content": "音效已加"},
        ]
        out = fn(hist, status="complete", task="贪吃蛇游戏")
        assert "已完成" in out[0]["content"], f"complete 应标已完成: {out[0]}"

    def test_short_history_returned_as_is(self):
        fn = self._fn()
        short = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好, 有什么可以帮你?"},
        ]
        out = fn(short, status="active", task="")
        assert out == short, "短历史原样保留 (压了反而伤追问精度)"

    def test_full_text_not_a_goal_store_key(self):
        """核心红线: 压缩后旧任务全文不再是 chat_history 里的子串钥匙。"""
        fn = self._fn()
        old_task = "请创建一个简单的 Python 脚本, 功能是打印 Hello, DAG Monitor Test!"
        hist = [
            {"role": "user", "content": old_task + " " + "pad" * 100},
            {"role": "assistant", "content": "done " + "z" * 200},
            {"role": "user", "content": "继续"},
            {"role": "assistant", "content": "ok"},
        ]
        out = fn(hist, status="interrupted", task="写 hello_dag_monitor.py 脚本")
        joined = " ".join(m["content"] for m in out)
        assert old_task not in joined, "压缩后旧任务全文必须不在 chat_history (goal_store 钥匙已拔)"


class TestCompressionNoteVisible:
    """① 补 (2026-11-20 用户现场「切了会话怎么没看到压缩」): 压缩只作用于喂模型的
    chat_history, 切会话屏幕上铺的「JSONL 全量」是给人翻账本的视图 (C11), 两者不是一回事。
    用户看不到压缩有没有发生 → 门槛命中时 _compression_note 打一句明示。
    门槛必须与 _compress_switched_session_history 完全一致。
    2026-12-01: 明示文案随摘要升级为 OpenCode 式 checkpoint (仍须含「已压缩」+「search_history」)。"""

    def _fn(self):
        from cli.handlers.session_handler import _compression_note
        return _compression_note

    def test_long_history_note_shown(self):
        fn = self._fn()
        hist = [
            {"role": "user", "content": "请创建一个 Python 脚本并写说明 " + "x" * 400},
            {"role": "assistant", "content": "已写完 " + "y" * 200},
            {"role": "user", "content": "你上次交付了什么"},
            {"role": "assistant", "content": "交付了 hello_dag_monitor.py"},
        ]
        note = fn(hist, status="running")
        assert note is not None, "门槛命中时必须给一句可见提示"
        assert "已压缩" in note and "search_history" in note, f"提示要说清压缩+查账本: {note!r}"
        assert "checkpoint" in note, f"2026-12-01 起提示应点名 OpenCode 式 checkpoint: {note!r}"
        assert "未完成" in note, "running 状态应标未完成"

    def test_note_states_completed(self):
        fn = self._fn()
        hist = [
            {"role": "user", "content": "写贪吃蛇 " + "a" * 300},
            {"role": "assistant", "content": "已完成 " + "b" * 300},
            {"role": "user", "content": "加音效"},
            {"role": "assistant", "content": "音效已加"},
        ]
        note = fn(hist, status="complete")
        assert note is not None and "已完成" in note, f"complete 应标已完成: {note!r}"

    def test_short_history_no_note(self):
        fn = self._fn()
        short = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好, 有什么可以帮你?"},
        ]
        assert fn(short, status="active") is None, "短历史没压缩 → 不打提示 (与 compress 门槛一致)"

    def test_empty_history_no_note(self):
        fn = self._fn()
        assert fn([], status="active") is None
        assert fn(None, status="active") is None

    def test_note_threshold_matches_compress(self):
        """门槛一致性红线: note 说「压缩了」当且仅当 compress 真的压缩 (条数变少)。"""
        from cli.handlers.session_handler import _compress_switched_session_history as comp
        for n in (0, 1, 2, 3, 4):
            # 3 条短内容 → 总量不足 400, 两者都该判定「不压缩」; 4 条长内容 → 压缩
            if n < 3:
                hist = [{"role": "user", "content": "短" * (n + 1)} for _ in range(n)]
            else:
                hist = [
                    {"role": "user" if i % 2 == 0 else "assistant", "content": "字" * 200}
                    for i in range(n)
                ]
            compressed = comp(hist, status="active", task="")
            actually = len(compressed) < len(hist)
            noted = self._fn()(hist, status="active") is not None
            assert actually == noted, f"n={n}: compress 实际压缩={actually}, note 判定={noted} (门槛不一致)"
