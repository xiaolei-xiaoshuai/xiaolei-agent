"""回归守卫: 快控类工具漏 timeout 参数自动落默认, 不再整条工具调用被拒
(2026-11-10, 小雷现场 4821fda5 "缺少 timeout 参数" 5 连废)

根因一句话:
  5b243093 把"所有工具调用必须显式带 timeout"做成硬门, 但 deepseek 等模型经常
  漏填 required 的 timeout 字段 → 连 read_file (8s 快控) 都被 ValueError 拒掉。
  小雷现场 4821fda5: 前 5 步 (3 个 read_file + 2 个 execute_shell) 有 5 步因
  "缺少 timeout 参数" 直接失败, 只剩 1 步成功, 轮次被烧光, 01~06 全没做完。

修复位置:
  - core/multi_agent_v2/agents/tool_executor.py::_model_timeout
    新增 _is_fast_ctrl 判定: TOOL_TIMEOUTS 值 ≤ 20s 的快控类工具
    (read_file/write_file/edit_file/search_files/git/快控持续操控/fetch_url)
    缺 timeout 或 timeout 非法时自动落 TOOL_TIMEOUTS 默认值, 不再报错;
    重活类 (execute_shell/execute_python/web_search/task/orchestrate/wait_agent)
    仍强制模型显式带 timeout (5b243093 原语义不变)。

契约 (守卫断言):
  ① 快控类 (TOOL_TIMEOUTS ≤ 20s) 缺 timeout → 返回默认值, 不抛
  ② 快控类 timeout 非法 (字符串/0/负数) → 返回默认值, 不抛
  ③ 重活类 缺 timeout → 仍抛 ValueError "缺少 timeout 参数" (原语义不变)
  ④ 重活类 带合法 timeout → 正常返回 (5b243093 行为保留)
  ⑤ 非 dict 入参: 快控类落默认, 重活类报错
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core.multi_agent_v2.agents.tool_executor import _model_timeout, _is_fast_ctrl, TOOL_TIMEOUTS


class TestFastCtrlDefault:
    """①② 快控类工具漏/错 timeout 不再报错, 自动落默认。"""

    def test_fast_ctrl_tools_are_detected(self):
        for t in ("read_file", "write_file", "edit_file", "search_files", "git",
                  "list_agents", "interrupt_agent", "followup_task", "fetch_url"):
            assert _is_fast_ctrl(t), f"{t} 应判为快控 (TOOL_TIMEOUTS={TOOL_TIMEOUTS.get(t)})"

    def test_heavy_tools_not_fast_ctrl(self):
        for t in ("execute_shell", "execute_python", "web_search",
                  "task", "orchestrate", "wait_agent"):
            assert not _is_fast_ctrl(t), f"{t} 应判为重活"

    @pytest.mark.parametrize("t", ["read_file", "write_file", "edit_file", "search_files", "git"])
    def test_missing_timeout_falls_back(self, t):
        got = _model_timeout({}, t)
        assert got == TOOL_TIMEOUTS[t], f"{t} 缺 timeout 应落默认 {TOOL_TIMEOUTS[t]}, 实际 {got}"

    @pytest.mark.parametrize("t,bad", [
        ("read_file", "abc"), ("write_file", "x"), ("edit_file", ""),
    ])
    def test_invalid_timeout_falls_back(self, t, bad):
        got = _model_timeout({"timeout": bad}, t)
        assert got == TOOL_TIMEOUTS[t], f"{t} 非法 timeout={bad!r} 应落默认 {TOOL_TIMEOUTS[t]}, 实际 {got}"

    @pytest.mark.parametrize("t", ["read_file", "write_file"])
    def test_zero_or_negative_timeout_still_raises(self, t):
        """②b 快控类对 0/负数仍报错 (和重活类口径一致, 只是缺省时才落默认)。"""
        with pytest.raises(ValueError, match="必须 > 0"):
            _model_timeout({"timeout": 0}, t)
        with pytest.raises(ValueError, match="必须 > 0"):
            _model_timeout({"timeout": -5}, t)

    def test_non_dict_args_fast_ctrl_falls_back(self):
        assert _model_timeout(None, "read_file") == TOOL_TIMEOUTS["read_file"]


class TestHeavyStillEnforced:
    """③④ 重活类 timeout 强制语义不变 (5b243093)。"""

    @pytest.mark.parametrize("t", ["execute_shell", "execute_python", "web_search",
                                   "task", "orchestrate", "wait_agent"])
    def test_missing_timeout_still_raises(self, t):
        with pytest.raises(ValueError, match="缺少 timeout"):
            _model_timeout({}, t)

    @pytest.mark.parametrize("t", ["execute_shell", "execute_python"])
    def test_valid_timeout_still_works(self, t):
        # XIAOLEI_TOOL_TIMEOUT_MAX 默认 600s 封顶 → 999s 被钳到 600
        import os
        old = os.environ.get("XIAOLEI_TOOL_TIMEOUT_MAX", "600")
        os.environ["XIAOLEI_TOOL_TIMEOUT_MAX"] = "2000"
        try:
            assert _model_timeout({"timeout": 999}, t) == 999.0
        finally:
            if old is None:
                os.environ.pop("XIAOLEI_TOOL_TIMEOUT_MAX", None)
            else:
                os.environ["XIAOLEI_TOOL_TIMEOUT_MAX"] = old

    def test_non_dict_args_heavy_still_raises(self):
        with pytest.raises(ValueError, match="缺少 timeout"):
            _model_timeout(None, "execute_shell")


class TestFastCtrlNoWastedRounds:
    """⑤ 现场语义: 快控工具不再因漏 timeout 烧掉一轮。"""

    def test_read_file_ignores_missing_timeout(self):
        """4821fda5 现场: 模型漏填 timeout 的 read_file 现在直接走默认 8s, 不报错。"""
        out = _model_timeout({"path": "/x/y"}, "read_file")
        assert out == 8.0, f"read_file 应落 8s 快控默认, 实际 {out}"
