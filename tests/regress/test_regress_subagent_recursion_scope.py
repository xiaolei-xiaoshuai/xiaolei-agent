# tests/regress/test_regress_subagent_recursion_scope.py
"""P1-3 回归守卫: 子代理递归开关会话级化 (不再读进程级 env)

根因(隐患诊断 V1 P1-3): spawn.py:241 用 os.environ.get("XIAOLEI_ALLOW_SUBAGENT_RECURSION")
读进程级 env — 一开全开, 该进程所有会话的子代理都允许递归 spawn, 无法按任务/角色单独开。

修复: 递归允许与否改由 spawn_subagent 的 allow_recursion 参数(会话级), 默认 False;
不再读进程 env。子代理内(未显式授权)强制 allow_recursion=False → task/orchestrate 进
disallowed, 无法再递归。

治本: 递归从"进程级全局开关"降为"每次 spawn 的会话级决策"。

验收:
  设全局 env XIAOLEI_ALLOW_SUBAGENT_RECURSION=1 但顶层未授权(allow_recursion 默认 False)时,
  子代理仍不能递归 (task/orchestrate 在 disallowed)。
"""
import inspect

from core.multi_agent_v2.agents.subagent import spawn


class TestRecursionScope:
    def test_no_env_read_in_spawn(self):
        """spawn_subagent 源码不再读进程级递归 env"""
        src = inspect.getsource(spawn.spawn_subagent)
        assert "XIAOLEI_ALLOW_SUBAGENT_RECURSION" not in src, "不应再读进程级递归 env"
        assert "allow_recursion" in src, "应改由 allow_recursion 参数控制"

    def test_recursion_flag_drives_disallow(self):
        """递归开关由参数驱动: _ALLOW_RECURSIVE = bool(allow_recursion), 非 env"""
        src = inspect.getsource(spawn.spawn_subagent).replace("        ", " ")
        assert "_ALLOW_RECURSIVE = bool(allow_recursion)" in src, \
            "_ALLOW_RECURSIVE 应来自 allow_recursion 参数(会话级), 非进程 env"

    def test_spawn_subagent_exposes_allow_recursion(self):
        sig = inspect.signature(spawn.spawn_subagent)
        assert "allow_recursion" in sig.parameters
        task_sig = inspect.signature(spawn.task)
        assert "allow_recursion" in task_sig.parameters
