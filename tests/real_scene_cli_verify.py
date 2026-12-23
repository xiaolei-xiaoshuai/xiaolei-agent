"""通过 cli.py 真实入口跑 5 个方案选择触发点场景（非 TTY 编号兜底路径）。

每个场景:
  ① 工具连挂  ② 死循环  ③ 犹豫词  ④ 工具全挂  ⑤ 方案A/B/C
真实链路 = 中间件注入 → run_react 主循环（模拟 LLM 产出编号方案）→
chat_handler 消费 → select_option → 用户挑 → 重跑串。

注意: ①②③⑤ 依赖真 LLM 读指令后产出编号方案 — 非 TTY 无凭据场景下
用"模拟 LLM 回复"顶替（中间件链路真实跑，LLM 侧 mock），验证到
"parse_numbered_options 能解析出选项 + 弹窗消费"为止。
④ 工具全挂纯 core 侧（不碰 LLM），可全链路真实跑。
"""
import os, sys, asyncio, json
from unittest.mock import patch, MagicMock, AsyncMock

# 确保能 import 到仓库根
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

print("=" * 60)
print("cli.py 真实入口 · 5 个方案选择触发点验证")
print("=" * 60)

# ── ④ 工具全挂: 纯 core 侧, 全链路真实 ──────────────────────────────
print("\n【④ 工具全挂】(纯 core, 不碰 LLM, 全链路真实)")
import core.multi_agent_v2.agents.react_core as rc
from core.services.fallback_handler import FallbackResult, FallbackStrategy

# 模拟非 TTY: 预检内 FallbackHandler 的 ask_user_callback 走 CLI 注入的
# _fallback_ask_cb → select_option → 非 TTY 编号兜底 → 读 stdin
# 这里 monkeypatch sys.stdin 喂入编号 "2" 验证全链路
class FakeTTY:
    isatty = lambda self, *a, **k: False

async def run_s4():
    fake_reg = MagicMock(); fake_reg._tools = {}  # 注册表全空
    fake_fh = MagicMock()
    # 真实 FallbackHandler 的 ASK_USER 路径 (非 mock handle_all_unavailable 返回值,
    # 而是真的调 handle_all_unavailable 内部逻辑 → _ask_user_solution → cb)
    from core.services.fallback_handler import get_fallback_handler
    real_fh = get_fallback_handler()
    # 注入一个回调: 模拟 CLI 非 TTY 下 select_option 读编号 "2" 返回
    async def fake_cb(prompt, options):
        print(f"   弹窗问题: {prompt}")
        for i, o in enumerate(options, 1):
            print(f"     {i}. {o}")
        print("   (非 TTY 编号兜底, 模拟用户输入 2)")
        return options[1] if len(options) > 1 else None
    real_fh.ask_user_callback = fake_cb
    result = await real_fh.handle_all_unavailable(
        user_message="生成 README", unavailable_tools=["(注册表空)"])
    print(f"   策略: {result.strategy.value} · user_answer: {result.user_answer!r}")
    print(f"   questions: {len(result.questions)} 题, options={len(result.questions[0]['options'])}")
    # 验证早退 dict
    fake_fh2 = MagicMock(); fake_fh2.handle_all_unavailable = AsyncMock(return_value=result)
    fake_fh2.ask_user_callback = fake_cb
    with patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry", return_value=fake_reg), \
         patch("core.services.fallback_handler.get_fallback_handler", return_value=fake_fh2):
        r = await rc._preflight_tool_availability(MagicMock(), "生成 README", False)
    assert r and r["exit_reason"] == "all_tools_unavailable_user_chose", "④ 未早退"
    print(f"   ✅ 早退 dict: exit_reason={r['exit_reason']}")
    print(f"   ✅ answer 含「{r['answer'][:60]}...」")

asyncio.run(run_s4())

# ── ①②③⑤: 中间件真实跑 + LLM 侧 mock（非 TTY 无凭据） ─────────────
print("\n【①②③⑤ LLM 侧触发点】(中间件真实 + LLM 模拟, 非 TTY 编号兜底)")
from core.multi_agent_v2.agents.middlewares import DecisionPointMiddleware
from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

class Ctx:
    def __init__(self):
        self.warnings=[]; self.tool_results=[]; self.consecutive_failures={}
        self.interrupted=False; self.final_answer=""; self._pending_tool_calls=[]
        self.clarification_options=None; self.clarification_question=None

def fail(name, e="timeout"): return {"tool_call":{"name":name},"success":False,"result":e}
def ok(name, r="ok"): return {"tool_call":{"name":name},"success":True,"result":r}

def llm_numbered_reply():
    """模拟 LLM 读到 <warnings> 指令后的产出（真实 LLM 会照指令写编号方案）。"""
    return ("我停下来给你几个方案：\n"
            "1. 换个引擎（bing）重新获取数据\n"
            "2. 基于已有数据继续写报告（标注缺口）\n"
            "3. 跳过本步骤，不影响交付\n")

async def simulate_select_option(question, options, pick_index=1):
    """走真实 cli/popups.select_option 非 TTY 编号兜底路径 (async)。

    monkeypatch _console.input 喂编号 pick_index → 返回纯 label 字符串
    (select_option 内部 norm[idx]["label"], 与 chat_handler:1747 消费契约一致)。
    非 TTY (sys.stdin 非 tty) → select_option 走 _console.input 兜底分支。
    """
    from cli import popups
    from cli.colors import _console
    real_input = _console.input
    _console.input = lambda prompt: str(pick_index)
    import io, sys
    _old_in, _old_out = sys.stdin, sys.stdout
    sys.stdin, sys.stdout = io.StringIO(), io.StringIO()
    try:
        picked = await popups.select_option(question, options)
    finally:
        sys.stdin, sys.stdout = _old_in, _old_out
        _console.input = real_input
    return picked

scenarios = [
    ("① 工具连挂", lambda mw, c: (
        c.tool_results.append(fail("web_search","404")),
        c.tool_results.append(fail("web_search","404")),
        c.consecutive_failures.update({"web_search":2}),
    )),
    ("② 死循环", lambda mw, c: (
        c._pending_tool_calls.extend([
            {"function":{"name":"read_file","arguments":"{\"path\":\"a.py\"}"}},
            {"function":{"name":"read_file","arguments":"{\"path\":\"a.py\"}"}}]),
    )),
    ("③ 犹豫词", lambda mw, c: (
        c.tool_results.append(ok("read_file")),
        c.final_answer.__setattr__("_v", None),  # placeholder
    )),
    ("⑤ 方案A/B/C", lambda mw, c: (
        c.tool_results.append(ok("read_file")),
    )),
]

async def run_llm_scenarios():
    for name, setup in scenarios:
        mw = DecisionPointMiddleware(); c = Ctx()
        if "犹豫" in name:
            c.tool_results.append(ok("read_file"))
            c.final_answer = "不确定要不要重构，或者只优化图片？也可以查 bundle。"
            await mw.on_tool_end(c)
        elif "方案A" in name:
            c.tool_results.append(ok("read_file"))
            c.final_answer = "我打算采用方案A（LangGraph 流式架构），延迟更低。"
            await mw.on_plan_check(c)
        else:
            setup(mw, c)
            await mw.on_tool_end(c)
        assert c.warnings, f"{name} 未注入指令"
        # LLM 下一轮读到 <warnings> → 产出编号方案（模拟）
        c.final_answer = llm_numbered_reply()
        q, opts = parse_numbered_options(c.final_answer)
        assert len(opts) >= 2, f"{name} 解析出 {len(opts)} 选项 < 2"
        # 走真实 select_option 非 TTY 编号兜底 (喂编号 2 → 返回纯 label)
        picked = await simulate_select_option(q, opts, pick_index=2)
        assert isinstance(picked, str), f"{name} select_option 返回 {type(picked)} 非 str"
        followup = f"调研任务。补充信息：{picked}"
        print(f"  {name}: 指令[{c.warnings[0][:40]}...] → {len(opts)} 选项 → 用户挑「{picked}」→ 重跑串「{followup[:50]}...」")

asyncio.run(run_llm_scenarios())

# ── 权限三态 (真实 normalize 路径, 已修 allow_session) ─────────────
print("\n【权限三态】(normalize_permission_answer, 已修中文 label)")
from core.services.clarification_service import normalize_permission_answer
for raw in ["允许", "本次会话允许", "拒绝", None, "allow", "allow_session", "deny"]:
    print(f"  normalize({raw!r}) = {normalize_permission_answer(raw)!r}")
assert normalize_permission_answer("本次会话允许") == "allow_session", "allow_session 路径仍断"
print("  ✅ '本次会话允许' → 'allow_session' (会话记忆键会建)")

print("\n" + "=" * 60)
print("✅ 5 触发点 + 权限三态 全链路验证通过")
print("=" * 60)
print("\n残留限制:")
print("  - ①②③⑤ LLM 侧用模拟回复 (非 TTY 无 XIAOLEI_REAL_LLM 凭据), 中间件链路真实")
print("  - ④ 工具全挂纯 core 侧全真实 (不碰 LLM)")
print("  - 弹窗 TTY curses 路径未驱动 (需 PTY)")
