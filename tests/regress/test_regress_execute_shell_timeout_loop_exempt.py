"""回归测试: execute_shell 超时配置 + orchestrator 循环检测对超时错误豁免

Bug (2026-10-17 /orchestrate 国际象棋实跑):
  6 agent 并发写 chess_game, 3 个被"循环检测命中: 同一错误连续出现"误杀。
  根因链: 沙盒复合命令 (mkdir&&ls&&for) 撞 TOOL_TIMEOUTS["execute_shell"]=20s
  上限 → 连续两次超时错误文案一致 → orchestrator 循环检测 hash 相同 → 判"死循环"杀掉。

修复 (A 治标 + B 治本):
  A. tool_executor.TOOL_TIMEOUTS["execute_shell"] 20s → 60s
     (沙盒权限网关+并发+多段命令, 20s 不够, 60s 覆盖)
  B. orchestrator 循环检测: 含"执行超时"/"TimeoutError"的 last_error
     用 timeout 桶单独 hash (f"timeout:{label}"), 连续两次同 label 超时
     不再触发"同一错误连续出现" break, 允许重试。

守卫目标: 防止后续重构把 execute_shell 超时改回 20s, 或把超时错误
重新混进循环检测 hash。
"""
import hashlib
import re


def test_execute_shell_timeout_is_60s():
    """TOOL_TIMEOUTS["execute_shell"] 必须是 60s (沙盒复合命令场景)"""
    from core.multi_agent_v2.agents.tool_executor import TOOL_TIMEOUTS
    assert TOOL_TIMEOUTS["execute_shell"] == 60, (
        f"execute_shell 超时应为 60s, 实际={TOOL_TIMEOUTS['execute_shell']}"
    )


def test_execute_shell_timeout_not_regressed_to_20s():
    """源码里 execute_shell 不应再出现 20s 超时字面量"""
    src = open("core/multi_agent_v2/agents/tool_executor.py", encoding="utf-8").read()
    m = re.search(r"TOOL_TIMEOUTS\s*=\s*\{([^}]+)\}", src, re.DOTALL)
    assert m, "TOOL_TIMEOUTS 字典未找到"
    block = m.group(1)
    line = next((ln for ln in block.splitlines() if "execute_shell" in ln), "")
    assert "60" in line, f"execute_shell 超时行应为 60s: {line}"
    assert "20" not in line, f"execute_shell 超时行不应含 20s: {line}"


def test_orchestrator_timeout_error_exempted_from_loop_detect():
    """orchestrator 循环检测: 超时错误不进"同一错误连续出现"的判定。

    2026-10-27 迁移（P4）：旧实现把超时错误映射到独立桶 `f"timeout:{label}"`，
    守卫断言该字面量出现在 `_is_timeout_err` 之后 400 字符内。P4 之后超时直接
    `raise`（不再走 schema 重试，交给外层 agent_timeout → failover 2× 墙重派），
    那个桶成了死代码，且注释变长把字面量挤出 400 字符窗口 —— 守卫按"窗口内的
    字面量"断言已不再反映真实契约。

    现在按**行为契约**断言（同样防回归，且不绑死实现细节）：
      1. 超时判定存在（异常类型 or "执行超时"/"TimeoutError" 文案）
      2. 判出超时后**在算 hash 之前就 raise** —— 这才是"不进循环检测"的保证
      3. 非超时错误仍按文案 hash，且 break 条件用该 hash（循环检测本身还在）
    """
    src = open("core/multi_agent_v2/orchestration/orchestrator.py", encoding="utf-8").read()
    idx = src.find('_is_timeout_err')
    assert idx > 0, "orchestrator 缺少 _is_timeout_err 超时豁免逻辑"
    # 取到本轮循环检测结束的位置（_prev_error_hash = _err_hash），不受注释长度影响
    end = src.find("_prev_error_hash = _err_hash", idx)
    assert end > idx, "orchestrator 缺少循环检测的 _prev_error_hash 赋值"
    block = src[idx:end]

    assert "asyncio.TimeoutError" in block, "超时判定应包含异常类型 (wait_for 的 str() 为空)"
    assert '"执行超时" in last_error' in block, "超时判定应保留中文文案兜底"
    assert "raise" in block, "超时错误必须直接 raise (不允许继续走 schema 重试/循环检测)"
    assert block.index("raise") < block.index("_err_hash"), (
        "超时的 raise 必须早于错误 hash 计算 —— 这才是'不进循环检测'的保证"
    )
    assert "hashlib.md5(last_error.encode())" in block, "非超时错误仍应按文案 hash"
    assert "_err_hash == _prev_error_hash" in block, (
        "循环检测 break 必须仍在 (防『顺手删掉循环检测』的回退)"
    )


def test_timeout_hash_differs_from_regular_error():
    """timeout 桶 hash 与普通错误 hash 必须不同 (防误豁免)"""
    label = "chess_core"
    timeout_hash = hashlib.md5(f"timeout:{label}".encode()).hexdigest()[:8]
    regular_hash = hashlib.md5("工具 execute_shell 执行超时(20s)".encode()).hexdigest()[:8]
    assert timeout_hash != regular_hash, "timeout 桶 hash 应与普通错误 hash 不同"
