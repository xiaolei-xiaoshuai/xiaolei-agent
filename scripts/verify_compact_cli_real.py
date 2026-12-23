#!/usr/bin/env python
"""压缩模板真实场景验证 (长对话 120 条, 真实 DeepSeek 7 层管线).

模拟一个真实的长会话: 用户反复追问 + 助手探查 + 工具结果, 累积到 8000 token
预算的 85% 以上, 触发 ContextCompactor.compact(force=True) → L3 LLM 压缩
(走改完的极简模板), 展示压缩前后 token 对比 + 摘要质量 + 5 关注点覆盖度.

用法: cd 小雷版agent && .venv/bin/python scripts/verify_compact_cli_real.py
"""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
load_dotenv(".env")

from core.memory.context_compactor import ContextCompactor
from core.memory.token_counter import count_messages_tokens


def build_long_dialog() -> list[dict]:
    """构造 120 条真实风格对话: 12 轮『读文件→报错→修→验证』循环.

    每轮 ~10 条消息 (user 追问 / assistant 探查 / tool 结果 / edit / 测试),
    12 轮覆盖不同文件 (shell_guard / compact_prompt / vector_store / mcp_client /
    tool_registry / session_db / context_budget / plugin_registry / goal_store /
    task_continuation / shell_guard2 / compact_prompt2), 模拟一个跨模块 debug 会话.
    """
    files = [
        ("shell_guard.py", "scan 漏拦 mv 到敏感路径", "shlex 拆参精确匹配"),
        ("compact_prompt.py", "9 段模板 LLM 抓不到重点", "改极简 5 关注点自由风格"),
        ("vector_store.py", "atexit flush 偶发丢数据", "毒丸半初始化 + 失败允许重试"),
        ("mcp_client.py", "同名 server 重复注册静默覆盖", "先清旧连接再写新配置"),
        ("tool_registry.py", "edit_file 9 级匹配占位", "只保留精确匹配不再降级"),
        ("session_db.py", "append-only 写坏事务隔离", "每行独立 commit + 幂等 upsert"),
        ("context_budget.py", "85% 线触发顺序反了", "先摘要再滑窗裁剪"),
        ("plugin_registry.py", "用户插件目录 import 期固化", "改懒解析 discover 时 resolve"),
        ("goal_store.py", "旧 goal 文件无界膨胀", "完成类 clear + GC 过期淘汰"),
        ("task_continuation.py", "-c 续接块被 goal-resume 重写抹掉", "块在场跳过重写"),
        ("shell_guard.py", "cp 目标路径同样漏检", "统一 mv/cp 目标参数扫描"),
        ("compact_prompt.py", "兜底仍输出 9 段占位符", "_template_summary 只填有信息项"),
    ]
    msgs: list[dict] = []
    for i, (fname, bug, fix) in enumerate(files):
        # 用户追问
        msgs.append({"role": "user", "content": f"第{i+1}个: {fname} 里 {bug}, 查一下根因先别改。"})
        # 助手探查 (读文件)
        msgs.append({"role": "assistant", "content": f"先读 {fname} 定位。", "tool_calls": [{"function": {"name": "read_file", "arguments": f'{{"path": "{fname}"}}'}}]})
        msgs.append({"role": "tool", "content": f"# {fname} 核心段\n... 发现 {bug} 的源头: 关键逻辑缺了防御 ..." })
        # 助手定位
        msgs.append({"role": "assistant", "content": f"根因清楚了: {bug}。修法: {fix}。动手前先写个回归复现。"})
        msgs.append({"role": "assistant", "content": "写回归测试。", "tool_calls": [{"function": {"name": "write_file", "arguments": f'{{"path": "tests/test_regress_{i}.py", "content": "..."}}'}}]})
        msgs.append({"role": "tool", "content": f"File written: tests/test_regress_{i}.py"})
        # 跑测试复现
        msgs.append({"role": "assistant", "content": "跑测试复现。", "tool_calls": [{"function": {"name": "execute_shell", "arguments": f'{{"command": "pytest tests/test_regress_{i}.py -x"}}'}}]})
        msgs.append({"role": "tool", "content": f"FAILED tests/test_regress_{i}.py::test_{i} - AssertionError 复现. 1 failed in 0.3s"})
        # 修
        msgs.append({"role": "assistant", "content": f"应用修复: {fix}。", "tool_calls": [{"function": {"name": "edit_file", "arguments": f'{{"path": "{fname}", "old": "...", "new": "..."}}'}}]})
        msgs.append({"role": "tool", "content": "Edit applied."})
        # 验证
        msgs.append({"role": "assistant", "content": "重跑验证。", "tool_calls": [{"function": {"name": "execute_shell", "arguments": f'{{"command": "pytest tests/test_regress_{i}.py"}}'}}]})
        msgs.append({"role": "tool", "content": f"{i+1} passed in 0.4s"})
        # 小结
        msgs.append({"role": "assistant", "content": f"第{i+1}个完成: {fname} 的 {bug} 已修 (修法: {fix}), 回归 {i+1} passed。"})
    return msgs


def main():
    msgs = build_long_dialog()
    pre = count_messages_tokens(msgs)
    print(f"构造长对话: {len(msgs)} 条消息 / {pre} tokens")
    print(f"模型预算 8000, 85% 触发线 = {int(8000*0.85)} tokens → {'会触发压缩' if pre >= 8000*0.85 else '未达线 (force 强压)'}")
    print("-" * 64)

    # 走真实 7 层管线 (含 L3 LLM 压缩, 改完的极简模板)
    t0 = time.time()
    compactor = ContextCompactor(model_limit=8000, compact_threshold=0.85)
    out = compactor.compact(msgs, force=True)
    elapsed = time.time() - t0

    post = count_messages_tokens(out)
    summary_msgs = [m for m in out if m.get("is_compact_summary")]
    kept = len(out) - len(summary_msgs)

    print(f"压缩耗时: {elapsed:.1f}s (真实 LLM 调用)")
    print(f"压缩后: {post} tokens (摘要 {len(summary_msgs)} 条 + 保留原文 {kept} 条)")
    print(f"节省: {pre-post} tokens ({(pre-post)/pre*100:.0f}%)")
    print(f"摘要字数: {len(summary_msgs[0]['content']) if summary_msgs else 0} 字")
    print("-" * 64)

    if summary_msgs:
        s = summary_msgs[0]["content"]
        print("=== 真实 LLM 摘要原文 (极简模板, 无字数限制) ===")
        print(s[:2500])
        if len(s) > 2500:
            print(f"\n... (余 {len(s)-2500} 字省略)")
        print("=" * 64)

    # 5 关注点覆盖度检查
    if summary_msgs:
        s = summary_msgs[0]["content"]
        checks = {
            "① 用户原话锚点": ("第" in s and "个" in s) or "追问" in s or "查一下根因" in s,
            "② 带具体文件路径": any(f in s for f in ("shell_guard.py", "vector_store.py", "compact_prompt.py")),
            "③ 卡点/报错原文": ("AssertionError" in s or "FAILED" in s or "报错" in s),
            "④ 下一步/当前状态": ("修" in s or "完成" in s or "passed" in s),
            "⑤ 无 9 段占位符": ("[LLM unavailable]" not in s and "Primary Request and Intent" not in s),
        }
        print("=== 5 关注点覆盖度 ===")
        for k, v in checks.items():
            print(f"  {'✅' if v else '❌'} {k}")
    else:
        print("⚠ 未产生 LLM 摘要 (可能 LLM 失败走兜底), 检查 LLM 通路")


if __name__ == "__main__":
    main()
