"""守卫: 只要模型给出了答案, 屏幕上就必须显示 —— 不许被收尾状态吞掉。

## 怎么发现的 (2026-10-20 真机)

`/switch 1b9a6925` 之后问"你刚刚完成了什么样的任务？用一段话回答，不要调用任何工具。"

- 模型答得很好, 完整总结落在 `artifacts/final_answer.md`:
  > 一句话总结：我完成了**百度热搜抓取 + 可视化 HTML 报告**，交付物在
  > `/Volumes/.../desktop/baidu_hot_search_report.html` …
- 但收尾状态是 `idle_round_limit` → `success=False`
- 旧 CLI 只有一句: `❌ 执行失败` —— 答案被吞, 用户以为它什么都没做

## 修法

把"怎么显示结果"收成单一函数 `_render_agent_result()`:
有答案 → 一定显示 (收尾不理想就带一行 ⚠️ 说明); 无答案才谈失败;
失败且 error 为空 → 说人话 ("模型没有输出正文就结束了"), 不再只打"执行失败"。
"""

from types import SimpleNamespace

import cli.handlers.chat_handler as ch


class _Capture:
    def __init__(self, monkeypatch):
        self.ok, self.err = [], []
        import cli.colors as colors
        monkeypatch.setattr(colors, "print_success", lambda t: self.ok.append(t))
        monkeypatch.setattr(colors, "print_error", lambda t: self.err.append(t))


def _r(success, output="", error="", exit_reason=""):
    return SimpleNamespace(success=success, output=output, error=error,
                           exit_reason=exit_reason)


def test_answer_is_shown_even_when_exit_is_idle_limit(monkeypatch):
    cap = _Capture(monkeypatch)
    ch._render_agent_result(_r(
        False,
        output="一句话总结：我完成了百度热搜抓取 + HTML 报告",
        exit_reason="idle_round_limit",
    ))
    assert cap.ok, "模型有答案就不许只打 ❌"
    assert "百度热搜抓取" in cap.ok[0], "答案正文必须原样显示"
    assert "不是报错" in cap.ok[0], "空闲收尾要说人话, 别吓用户"
    assert "未按预期收尾" not in cap.ok[0], "常见收尾方式不必报成异常"
    assert not cap.err, "不该同时打 ❌"


def test_answer_is_shown_even_when_error_is_loop_check(monkeypatch):
    cap = _Capture(monkeypatch)
    ch._render_agent_result(_r(
        False,
        output="文件已写入 ~/Desktop/x.md (3746 字符)",
        error="循环检测：x.md 已被读取 5 次无写入，强制停止",
    ))
    assert cap.ok and "3746 字符" in cap.ok[0]
    assert not cap.err


def test_no_answer_no_error_says_something_useful(monkeypatch):
    cap = _Capture(monkeypatch)
    ch._render_agent_result(_r(False, output="", error="", exit_reason="agent_declared_complete"))
    assert cap.err, "真没答案才打 ❌"
    assert "没拿到回答" in cap.err[0], "不许只留光秃秃的 '执行失败'"
    assert "执行失败" not in cap.err[0]


def test_real_failure_still_reports_reason(monkeypatch):
    cap = _Capture(monkeypatch)
    ch._render_agent_result(_r(False, output="", error="llm_timeout"))
    assert cap.err == ["❌ llm_timeout"], "有明确错误就照实说, 不要改写成兜底话术"


def test_success_prints_answer(monkeypatch):
    cap = _Capture(monkeypatch)
    ch._render_agent_result(_r(True, output="好的，任务已完成"))
    assert cap.ok and "任务已完成" in cap.ok[0]
    assert not cap.err
