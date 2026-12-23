"""回归守卫: /btw 插问答不得给出兑现不了的「我可以执行」承诺 (2026-11-18 用户现场).

现场: 用户在 btw 侧栏问「查找 GitHub 上面的热搜」, 答案是
「当前对话记录中尚未出现 GitHub 热搜数据，无法直接提供。如果需要，
我可以继续执行搜索 GitHub 热搜的操作。」— 后半句是**假承诺**:
btw 是单轮无工具 LLM 直答 (router.chat, 无 fetch/无 ReAct), 结构上就
执行不了任何操作, 系统提示词本身还写着「不要执行任何操作」。用户看到
「我可以继续执行」以为它会做, 实际永远不会做 → 「没法执行任务」。

定案 (本守卫锁定):
  1. _BTW_SYSTEM 必须明示: 无工具 / 不能抓取执行写文件; 需要新数据时
     路由到主输入框发指令, 不说「我可以执行」式承诺。
  2. _answer_btw 保持单轮无工具直答 (router.chat 单一出口, 无工具循环 /
     无子代理派生) — btw 是旁路插话, 要快; 需要执行的问题走主流程。
"""
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_BTWH = _REPO / "cli" / "handlers" / "btw_handler.py"


def _src():
    return _BTWH.read_text(encoding="utf-8")


def _fn(name: str) -> str:
    """取某函数体到下一个顶层 def/class 为止的源码段."""
    src = _src()
    start = src.index(f"def {name}")
    markers = [m for m in (src.find("\ndef ", start + 10), src.find("\nclass ", start + 10)) if m != -1]
    end = min(markers) if markers else len(src)
    return src[start:end]


class TestNoToolPromisePrompt:
    def test_system_prompt_says_no_tools(self):
        """提示词必须明示 btw 无工具、不能抓取/执行/写文件 (根治假承诺的源头)."""
        src = _src()
        assert "你没有任何工具" in src, "btw 直答应明示无工具"
        assert "网络抓取" in src and "写文件" in src, "应列出不能做的操作类型"

    def test_system_prompt_routes_new_data_requests(self):
        """需要新数据/操作时 → 路由主输入框, 不许说『我可以执行』."""
        src = _src()
        assert "主输入框" in src, "应把执行类需求路由到主输入框"
        assert "兑现不了" in src, "应禁止兑现不了的承诺"

    def test_old_bare_prompt_not_reverted(self):
        """旧的裸提示词 (只说『不要执行任何操作』但没有路由出口) 不许原样回来."""
        m = _src()[_src().index("_BTW_SYSTEM"):]
        m = m[:m.index("\n\n", m.index(")"))]
        assert "网络抓取" in m, "_BTW_SYSTEM 必须带无工具 + 路由条款, 不能回退到旧 4 句版"


class TestAnswerPathStaysToolless:
    def test_single_shot_router_chat(self):
        """_answer_btw 单一 LLM 出口 = router.chat (单轮直答, 保持快)."""
        fn = _fn("_answer_btw")
        assert "router.chat(" in fn
        assert "max_tokens" in fn, "插话直答必须 token 有界"

    def test_no_tool_loop_no_spawn(self):
        """btw 不得长出工具循环 / 子代理 / 执行通道 (需要执行 → 走主流程)."""
        fn = _fn("_answer_btw")
        for bad in ("run_react", "spawn", "execute_shell", "fetch_url(", "tool"):
            assert bad not in fn, f"_answer_btw 不得引入 {bad!r} (保持旁路插话语义)"

    def test_context_is_ledger_recent_only(self):
        """上下文只取账本 recent (最近 N 条), 不拉全量会话."""
        assert "ledger.recent(" in _src()
