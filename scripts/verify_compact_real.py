#!/usr/bin/env python
"""压缩模板升级 · 真实 LLM 效果验证。

构造一段有信息量的"修 bug"多轮对话 (~3~4k token), 走真实 DeepSeek 调
L3LLMCompaction.compact(), 展示:
  1. 压缩前 token → 压缩后 token (实际压缩率)
  2. 摘要原文 (极简风格输出长什么样)
  3. 摘要字数 (模板约束 ≤300 字, 看 LLM 是否遵守)
  4. 是否保留用户原话锚点 / 是否覆盖 5 关注点
  5. 对比: 机械兜底 _template_summary (LLM 挂了走这条) 的输出质量

用法:
  cd 小雷版agent && .venv/bin/python scripts/verify_compact_real.py
"""
import os, sys, json, re
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
load_dotenv(".env")

from core.memory.l3_llm_compaction import L3LLMCompaction
from core.memory.token_counter import count_messages_tokens

# ── 构造一段真实的"修 bug"多轮对话 (模拟主代理+子代理探查过程) ──
SAMPLE_MESSAGES = [
    {"role": "user", "content": "帮我看下 shell_guard.py 为什么 mv 到敏感路径没被拦住, 修一下。"},
    {"role": "assistant", "content": "好的, 我先读 shell_guard.py 看看当前的路径校验逻辑。", "tool_calls": [{"function": {"name": "read_file", "arguments": "{\"path\": \"core/multi_agent_v2/tools/shell_guard.py\"}"}}]},
    {"role": "tool", "content": "def scan(cmd):\n  # 检查命令是否含高危路径\n  for p in SENSITIVE_PATHS:\n    if p in cmd:\n      return True\n  # BUG: 只查了命令字符串里的字面路径, mv/cp 的目标路径在参数里, 没查到"},
    {"role": "assistant", "content": "找到问题了: scan 只在 SENSITIVE_PATHS 里做 `p in cmd` 子串匹配, 但 `mv x /Users/a/.ssh` 这类命令的敏感路径是参数, 子串匹配漏了带空格拼接的写法。我写个回归测试先复现。", "tool_calls": [{"function": {"name": "write_file", "arguments": "{\"path\": \"tests/test_shell_guard_bounds.py\", \"content\": \"...\"}"}}]},
    {"role": "tool", "content": "File written: tests/test_shell_guard_bounds.py (12 lines)"},
    {"role": "assistant", "content": "现在跑测试复现。", "tool_calls": [{"function": {"name": "execute_shell", "arguments": "{\"command\": \"python -m pytest tests/test_shell_guard_bounds.py -x\"}"}}]},
    {"role": "tool", "content": "FAILED tests/test_shell_guard_bounds.py::test_mv_to_senstive - AssertionError: 敏感路径未拦截. 1 failed, 5 passed in 0.4s"},
    {"role": "assistant", "content": "确认复现: mv 到敏感路径确实漏拦。根因是子串匹配。我改成用 shlex 拆参数后逐 token 精确匹配敏感路径。", "tool_calls": [{"function": {"name": "edit_file", "arguments": "{\"path\": \"core/multi_agent_v2/tools/shell_guard.py\", \"old\": \"if p in cmd\", \"new\": \"if any(p == tok for tok in shlex.split(cmd))\"}"}}]},
    {"role": "tool", "content": "Edit applied to shell_guard.py"},
    {"role": "assistant", "content": "再跑一遍测试确认修复。", "tool_calls": [{"function": {"name": "execute_shell", "arguments": "{\"command\": \"python -m pytest tests/test_shell_guard_bounds.py\"}"}}]},
    {"role": "tool", "content": "6 passed in 0.5s"},
    {"role": "assistant", "content": "修好了。根因是 shell_guard 对 mv/cp 的目标路径只做了子串匹配, 漏了参数形式的敏感路径。改成 shlex 拆参后逐 token 精确匹配, 6 个测试全过。"},
]


def main():
    # 模型上限调大, 让 should_compact 通过 (force 也行)
    l3 = L3LLMCompaction(model_limit=2000, compact_threshold=0.5, force_threshold=0.6)

    pre_tokens = count_messages_tokens(SAMPLE_MESSAGES)
    print(f"压缩前: {pre_tokens} tokens ({len(SAMPLE_MESSAGES)} 条消息)")
    print("-" * 60)

    # 走真实 LLM 压缩 (force=True 跳过阈值)
    result = l3.compact(SAMPLE_MESSAGES, force=True, compact_type="base")

    if result.get("skipped"):
        print("压缩被 skip (阈值未达), 强制参数未生效")
        return

    post_tokens = result["post_compact_token_count"]
    summary = result["summary_text"]
    saved = pre_tokens - post_tokens

    print(f"压缩后: {post_tokens} tokens (boundary + summary + 保留 6 条消息)")
    print(f"节省:   {saved} tokens ({saved/pre_tokens*100:.0f}%)")
    print(f"摘要字数(中文字符): {len(summary)}")
    print("-" * 60)
    print("=== 真实 LLM 摘要原文 (极简风格) ===")
    print(summary)
    print("=" * 60)

    # 校验
    print("\n=== 效果判定 ===")
    # 1. 是否保留用户原话锚点
    user_anchor = "shell_guard.py 为什么 mv 到敏感路径" in summary or "mv" in summary
    print(f"① 保留用户原话锚点: {'✅' if user_anchor else '❌'} (摘要里提到 mv/敏感路径)")
    # 2. 是否覆盖关键事实: 文件路径
    has_file = "shell_guard.py" in summary or "test_shell_guard_bounds" in summary
    print(f"② 带具体文件路径:   {'✅' if has_file else '❌'}")
    # 3. 是否提到根因 (shlex/子串匹配)
    has_rootcause = ("shlex" in summary) or ("子串" in summary) or ("精确匹配" in summary)
    print(f"③ 提到根因:        {'✅' if has_rootcause else '❌'}")
    # 4. 字数约束 ≤300 (模板要求)
    print(f"④ 字数≤300 约束:   {'✅' if len(summary)<=300 else '⚠ 超出('+str(len(summary))+')'}")
    # 5. 没有 9 段占位符废话
    no_9section = not re.search(r"(^|\n)\s*1\.\s*(原任务|Task)\s*:", summary) and "## 1." not in summary
    print(f"⑤ 无 9 段占位符:   {'✅' if no_9section else '❌'}")

    print("\n=== 对比: 机械兜底 _template_summary (LLM 不可用路径) ===")
    fb = l3._template_summary(SAMPLE_MESSAGES)
    print(fb)
    print(f"\n兜底字数: {len(fb)} | 兜底是否提到根因: {'shlex' in fb or '子串' in fb}")


if __name__ == "__main__":
    main()
