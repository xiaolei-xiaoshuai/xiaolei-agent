"""回归守卫: execute_shell 探查去重 blocking (2026-10-16 治"刹不住脚")。

根因 (真实场景 cli.py 实测): 百度热搜任务 agent 反复 `ls ~/Desktop` 变体重查 9 次,
原提示级去重 (tool_registry.py:1093-1097 旧版 `[重复命令]` / `[探查意图重复]` 文本)
被 LLM 无视 — 工具照常执行、刀5 forced_instructions 注入 5 轮均无效, 480s 烧没零产出。
OpenCode 对照: 重复探查去重应是 blocking (拒绝执行), 不是 advisory (提示文本)。

修复: tool_registry.py `_handle_execute_shell` 的 `_cmd_count` 检测升级为
success=False 拒绝执行 — 精确命令 ≥3 次拒绝, 语义意图 (写法不同同一探查) ≥3 次同样拒绝,
把"真实失败"压力喂回工具结果, LLM 看到 success=False 才有动力换 write_file 收尾。

守卫断言:
- 首次执行 → success 正常 (不被误杀)
- 精确命令第 3 次 → success=False 拒绝
- 语义意图 (ls/grep 写法不同同一目标) 第 3 次 → success=False 拒绝
- _cmd_count 手动全清后计数从零开始 (本测试不传 _session_id → 全部落 "_global" 桶)

语义迁移注记 (2026-10-17 缺陷2): 计数已改为会话分桶 (<_session_id>|<key>,
tool_executor 注入), run_react 入口不再全清 — 跨轮累计正是治"用户再问又重查循环"。
本测试无 _session_id 调用全部落 "_global" 桶, blocking 行为不变;
"重置"手段从 run_react 入口自动全清变为手动全清/异会话隔离。
跨轮累计行为由 test_regress_shell_dedup_cross_turn.py 守卫。

语义迁移注记 (2026-10-19, OpenCode 事实锚定): 去重信号从"**次数**"改为"**事实**" —
同一 key 只有**连续 ≥3 次返回完全相同的结果**才硬拒; 若某次拿到了**不同**输出 (有新信息),
计数清零、不再拒。旧的"同一意图 ≥3 次无条件拒"会误杀真·有进展的重复探查 (百度热搜事故),
故本文件断言随之迁移:
- 同命令第 3 次 (输出相同) → 仍硬拒 (blocking 保持);
- 同一意图换写法 → 仅当**输出相同**时才拒 (原可用真实桌面 `grep 百度` 命中不同文件名 →
  属"新信息", 新语义下**不**拒); 本测试改用恒无匹配的 grep 保证输出一致, 以隔离
  "意图归一"这一被守卫点。
事实锚定新口径由 test_regress_shell_dedup_output_fact.py 专项守卫。
"""
import asyncio
from types import SimpleNamespace

from core.multi_agent_v2.tools import tool_registry


def _reset():
    """手动全清计数桶 (旧: run_react 入口自动清; 现: 会话分桶后仅测试/维护用)。"""
    tool_registry._handle_execute_shell._cmd_count = {}


def _call(command, mode="local"):
    _reset()
    r = asyncio.run(tool_registry._handle_execute_shell({"command": command, "mode": mode}))
    return r


class TestFirstRunNotBlocked:
    def test_ls_desktop_first_run_succeeds(self):
        _reset()
        r = asyncio.run(tool_registry._handle_execute_shell(
            {"command": "ls ~/Desktop", "mode": "local"}))
        # 首次执行不得被 blocking 拒杀 (正常返回, success 不得为 False)
        assert r.get("success") is not False, f"首次执行被误拒: {r}"


class TestExactCommandBlocking:
    def test_same_command_third_run_refused(self):
        """同一精确命令第 3 次 → success=False 拒绝执行 (blocking)。"""
        _reset()
        for _ in range(2):
            r = asyncio.run(tool_registry._handle_execute_shell(
                {"command": "ls -la ~/Desktop", "mode": "local"}))
            assert r.get("success") is not False, "前 2 次不得拒"
        r = asyncio.run(tool_registry._handle_execute_shell(
            {"command": "ls -la ~/Desktop", "mode": "local"}))
        assert r.get("success") is False, "第 3 次同命令必须 success=False 拒绝"
        assert "执行" in str(r.get("result", "")), "拒绝理由须说明已执行过"

    def test_distinct_commands_independent(self):
        """不同命令互不影响计数 — 各自 <3 时都放行。"""
        _reset()
        for i in range(2):
            r1 = asyncio.run(tool_registry._handle_execute_shell(
                {"command": "ls ~/Desktop", "mode": "local"}))
            r2 = asyncio.run(tool_registry._handle_execute_shell(
                {"command": "cat ~/notes.md", "mode": "local"}))
            assert r1.get("success") is not False
            assert r2.get("success") is not False


class TestSemanticIntentBlocking:
    def test_variant_ls_same_intent_third_refused(self):
        """写法不同但同一探查意图 (ls 桌面 + grep 过滤) 且**输出相同** → 第 3 次拒绝。

        复现实测事故: ls -la ~/Desktop | grep -iE "热搜" 与 ls ~/Desktop | grep baidu
        命令文本逐条不同, 但 _shell_intent_key 归一为同一意图 (ls:/users/.../desktop:F),
        连查 3 次都**没有新信息**时必须拒绝 (这是"9 次变体重查"的根治点)。

        2026-10-19 事实锚定迁移: 用恒无匹配的 grep 模式保证 3 次输出完全一致 — 隔离
        "意图归一 + 无新信息" 这一被守卫点 (原用 `grep 百度` 会命中真实桌面文件名 →
        输出不同 → 新语义下属"有新信息", 正确地不再拒, 故不再适用)。
        """
        _reset()
        # 1st: 精确命令 + 意图各 +1
        r1 = asyncio.run(tool_registry._handle_execute_shell(
            {"command": 'ls -la ~/Desktop | grep -iE "zzz_nomatch_a"', "mode": "local"}))
        assert r1.get("success") is not False, "第 1 次不得拒"
        # 2nd: 改写法同一意图 (grep 模式/管道写法不同, 但同样无匹配 → 输出相同)
        r2 = asyncio.run(tool_registry._handle_execute_shell(
            {"command": 'ls ~/Desktop 2>/dev/null | grep -iE "zzz_nomatch_b"', "mode": "local"}))
        assert r2.get("success") is not False, "第 2 次不得拒"
        # 3rd: 同一意图再换写法, 输出仍相同 → 意图无进展 ≥3 → 拒绝
        r3 = asyncio.run(tool_registry._handle_execute_shell(
            {"command": 'ls -la ~/Desktop 2>/dev/null | grep -iE "zzz_nomatch_c"', "mode": "local"}))
        assert r3.get("success") is False, "同一探查意图连续 3 次无新信息必须 success=False"
        text = str(r3.get("result", ""))
        assert "同一目标" in text or "意图相同" in text, f"拒绝理由须点明意图重复: {text[:120]}"


class TestCounterReset:
    def test_reset_clears_state(self):
        """手动全清 _cmd_count 后计数从零 — 2026-10-17 起 run_react 入口不再自动清
        (会话分桶, 跨轮累计), 全清是测试/维护手段; 本测试无 _session_id → 全落 "_global" 桶。"""
        _reset()
        for _ in range(3):
            asyncio.run(tool_registry._handle_execute_shell(
                {"command": "echo hi", "mode": "local"}))
        # 重置前 echo hi 已 3 次; 重置后首次必须放行
        _reset()
        r = asyncio.run(tool_registry._handle_execute_shell(
            {"command": "echo hi", "mode": "local"}))
        assert r.get("success") is not False, "重置后不得携带旧计数误拒"
