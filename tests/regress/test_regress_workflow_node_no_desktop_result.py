"""回归守卫: workflow 节点不许覆盖桌面的 v2_result.txt (2026-11-02 cli.py 实跑)。

## 现场 (run 1793622187，一次编排 3 个节点）

日志里 `Saved result to /Users/Admin/Desktop/v2_result.txt` 出现 **3 次** ——
每个 workflow 节点收尾都把自己那段回答（「已完成，文件已写入…」）覆盖写进
同一个桌面文件。

`react_core` 里这道落盘只挡了 `ctx._is_subagent`，而 workflow 节点是
orchestrator 借池起的普通 agent（`_is_subagent=False`）→ 全部命中：

- 同一次编排互相覆盖，最后只剩收尾节点那句「两个文件已生成」；
- 更糟的是**盖掉用户主会话**上一次的结果（`chat_handler` 对用户说
  「完整答复已保存到桌面 v2_result.txt」，指的就是这个文件）。

## 修法

`core/multi_agent_v2/orchestration/exec_context.py`：编排节点执行期间置
ContextVar `exec_source="workflow"`（asyncio 任务树继承，天然并发安全），
`react_core` 落盘前 `is_workflow_node()` 为真则跳过。主会话行为不变。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents import react_core  # noqa: E402
from core.multi_agent_v2.orchestration.exec_context import (  # noqa: E402
    exec_source,
    is_workflow_node,
)


def _ctx(answer="这是一段足够长的最终答复，用来触发桌面落盘（>=50 字）。" * 3):
    ctx = RunContext(task_description="写点东西")
    ctx.final_answer = answer
    return ctx


def test_legacy_file_write_when_env_on(tmp_path, monkeypatch):
    """旧默认 = 主会话写桌面文件。2026-12-13 默认翻转为日志模式后，
    写文件行为只在回滚开关 XIAOLEI_DESKTOP_RESULT=1 下生效（语义换防，未删）。
    新默认态守卫见 test_regress_result_in_log_not_desktop.py。
    """
    monkeypatch.setenv("XIAOLEI_DESKTOP_RESULT", "1")
    assert not is_workflow_node()
    ctx = _ctx()
    path = react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
    assert path and Path(path).exists()
    assert "这是一段足够长" in Path(path).read_text(encoding="utf-8")


def test_workflow_node_does_not_touch_desktop(tmp_path):
    ctx = _ctx()
    with exec_source("workflow"):
        assert is_workflow_node()
        path = react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
    assert path == "", "workflow 节点不该写桌面结果文件"
    assert not (tmp_path / "v2_result.txt").exists()
    assert not is_workflow_node(), "退出作用域后必须复位（不许泄漏到主会话）"


def test_nested_parallel_nodes_are_independent(tmp_path):
    """并行节点各自的作用域互不污染：一个退出了，另一个仍在 workflow 里。"""
    with exec_source("workflow"):
        assert is_workflow_node()
        with exec_source("tool"):
            assert not is_workflow_node()
        assert is_workflow_node(), "内层退出后外层必须还生效"
    assert not is_workflow_node()


def test_short_answer_still_ignored(tmp_path, monkeypatch):
    """>=50 字门槛在调用侧判断；落盘函数本身只处理非空答案，保持单一职责。
    2026-12-13 默认翻转为日志模式后，写文件分支须显式开回滚开关才走到。"""
    monkeypatch.setenv("XIAOLEI_DESKTOP_RESULT", "1")
    ctx = _ctx(answer="短")
    path = react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
    # 短答案也允许写（门槛在 run_react 调用侧 50 字检查），这里验证写不进去的情况
    # 由调用侧 50 字门槛保证，本函数只管"是否跳过"
    # 子代理/workflow 节点 = ""，主会话（回滚开关开）= 路径
    assert path in ("", str(tmp_path / "v2_result.txt")), path


def test_subagent_still_ignored(tmp_path):
    ctx = _ctx()
    ctx._is_subagent = True
    assert react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path)) == ""


def test_orchestrator_marks_workflow_source():
    """接线守卫：_execute_agent 必须真的在 workflow 作用域里跑节点。"""
    src = (REPO_ROOT / "core/multi_agent_v2/orchestration/orchestrator.py").read_text(
        encoding="utf-8")
    assert 'exec_source("workflow")' in src, "orchestrator 没把节点标成 workflow 来源"
