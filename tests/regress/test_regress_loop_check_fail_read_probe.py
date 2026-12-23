"""回归守卫: 循环检测"同文件读 5 次无写入"对【读失败/不存在的文件】的探查型
反复读应降级为强制作结而非硬杀 (B 修复)。

根因 (2026-10-18 第2次 /orchestrate 国际象棋实跑坐实):
  integration 节点反复 read_file 一个【不存在的】 chess_ui_render.js 做存在性
  校验 (该文件是上游 chess_ui 节点崩溃没写出来的), 撞 middlewares.py:774
  "读 5 次无写入"硬停 exit_reason=loop_check_force_stop → 验证/探查型任务被误杀。
  旧豁免只认"自己本会话写过的文件"(ctx._written_file_paths), 读不到自己没写
  过的上游产物 / 不存在的文件 → 一律硬杀。

修法 (middlewares.py Layer 6a):
  新增 self._read_fail_paths — 记录 read_file 返回 success=False 的路径。
  撞 5 次阈值时, 该文件若曾读失败 (不存在/无权限) → 视为探查, 降级强制作结
  (jump_to=continue) 而非硬杀 (jump_to=end + loop_check_force_stop)。
  真死循环 (反复读【已存在的】文件刷上下文) 仍硬杀, 红线不退让。

守卫: 直接驱动 LoopDetectionMiddleware.on_plan_check 的 Layer 6a 路径 —
  构造 ctx.tool_results 为 5 条同路径 read_file success=False, 断言返回
  jump_to='continue' (强制作结) 而非 'end' (硬杀)。
"""
import sys
from pathlib import Path
from types import SimpleNamespace
import os
import asyncio

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)


def _make_mid():
    from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware
    return LoopDetectionMiddleware()


class _FakeCtx:
    """最小 ctx — 只提供 LoopDetection 读取/写入的字段。"""
    def __init__(self, tool_results, pending=None):
        self.tool_results = tool_results
        self._pending_tool_calls = pending or []
        self.warnings = []
        self.forced_instructions = ""
        self.interrupted = False
        self.interrupted_reason = ""
        self.last_error = ""
        self.exit_reason = ""
        self._written_file_paths = set()
        self.plan = []  # Layer 0 需要: 检测 LLM 是否在重复写已完成步骤的文件


def _read_result(path, success, result=""):
    return {"tool_call": {"name": "read_file", "arguments": {"path": path}},
            "success": success, "result": result}


def _read_placeholder(path):
    """读成功但工具层判定"内容未变/已在上下文" → 事实锚定口径下的"无进展读"。"""
    return {"tool_call": {"name": "read_file", "arguments": {"path": path}},
            "success": True, "result": "[已读] 内容已在上下文中（已读 2 次）。"}


class TestFailReadProbeNotHardKilled:
    def test_five_reads_of_missing_file_downgrade(self):
        """反复读同一个【不存在的】文件 5 次 → 强制作结 (continue), 非硬杀 (end)。"""
        m = _make_mid()
        missing = "/tmp/nonexistent_fixture_xyz.js"
        ctx = _FakeCtx([_read_result(missing, False)] * 5)
        # 模拟 on_plan_check 内的 Layer 6a 单次扫描: 需把偏移清零让 5 条都被计
        m._read_scan_offset = 0
        # 直接调 on_plan_check 走完整路径 (它含 Layer 1-6b, 只有 6a 会命中)
        hr = asyncio.run(m.on_plan_check(ctx))
        # 读失败路径应降级为 continue (强制作结), 绝不应硬杀 end
        assert hr.jump_to == "continue", (
            f"读不存在的文件 5 次被硬杀 (jump_to={hr.jump_to}), B 修复未生效 — "
            f"验证/探查型任务误杀回归"
        )
        assert not ctx.interrupted, "读失败探查型不应置 interrupted=True (硬杀标志)"
        assert ctx.exit_reason != "loop_check_force_stop", (
            "读失败探查型不应标 loop_check_force_stop"
        )

    def test_five_reads_of_existing_file_still_hard_killed(self):
        """【反例红线】反复读同一个【已存在且读成功】的文件 5 次 → 仍硬杀 (end)。

        这是真死循环: 反复读已存在的文件刷上下文, 不退让。

        迁移 (2026-10-19 事实锚定): 结果由空串改为 [已读] 占位 —
        新口径下"读成功但返回真实内容" = 有进展 (天然清零), 只有"工具层判定
        内容未变"的重复读才算无进展死循环; 空串无法区分二者, 故显式给占位。
        """
        m = _make_mid()
        existing = "/tmp/existing_fixture_ok.js"
        ctx = _FakeCtx([_read_placeholder(existing)] * 5)
        m._read_scan_offset = 0
        hr = asyncio.run(m.on_plan_check(ctx))
        # 读成功的已存在文件 5 次"无进展", 且未写过、非跨文件探查 → 硬杀
        assert hr.jump_to == "end", (
            f"反复无进展读已存在文件 5 次应仍硬杀 (jump_to={hr.jump_to}), 真死循环红线"
        )
        assert ctx.interrupted is True
        assert ctx.exit_reason == "loop_check_force_stop"


class TestFailPathResetOnWrite:
    def test_write_success_clears_fail_paths(self):
        """写成功后, 之前记为读失败的路径被重置 — 后续再读是正常流程。"""
        m = _make_mid()
        path = "/tmp/x_after_write.js"
        # 先读失败一次
        ctx1 = _FakeCtx([_read_result(path, False)])
        m._read_scan_offset = 0
        asyncio.run(m.on_plan_check(ctx1))
        assert path in m._read_fail_paths, "读失败路径未记入 _read_fail_paths"
        # 再写成功一次 → 应清空
        ctx2 = _FakeCtx([{"tool_call": {"name": "write_file", "arguments": {"path": path}},
                           "success": True, "result": ""}])
        m._read_scan_offset = 0
        asyncio.run(m.on_plan_check(ctx2))
        assert path not in m._read_fail_paths, "写成功后未重置 _read_fail_paths"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
