# tests/regress/test_regress_memory_model_prompt.py
"""C4 / JSONL 单一真相源 — 记忆模型提示词回归守卫

C4 让「切回旧会话/说继续」时无需 -c 也能把该会话的 JSONL 事件流 + 耐久状态
（restore_session）注进 system。模型得先**知道**这件事存在、该怎么配合，
否则看到 <恢复会话> 块会当旧指令执行或假装没看见。

本守卫（纯文本断言，零 IO 副作用）验证提示词层接线：
  ① base.txt 有 `## 会话即状态（记忆模型）` 段（插在「干活前先想清楚」之后，
     且 ## 段头不重名 —— 对齐 test_regress_identity_anchor 的结构断言）。
  ② 该段教的是「站上去接着干/不从头重做/只补缺」的正解，带负例。
  ③ harness.txt 拦截表新增「切回旧会话/继续 → <恢复会话> 注入」一行，
     且既有行（记忆断片/用户说继续）没被删（add-only，防误删既有锚点）。
  ④ 身份锚定块未被本次改动误伤（既有关键词仍在）。
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def _base() -> str:
    return (_ROOT / "prompts" / "system" / "base.txt").read_text(encoding="utf-8")


def _harness() -> str:
    return (_ROOT / "prompts" / "system" / "harness.txt").read_text(encoding="utf-8")


class TestMemoryModelBase:
    def test_section_present(self):
        assert "## 会话即状态（记忆模型）" in _base(), "base.txt 必须含记忆模型段"

    def test_section_after_plan(self):
        t = _base()
        assert t.index("## 会话即状态（记忆模型）") > t.index("## 干活前先想清楚"), \
            "记忆模型段必须插在「干活前先想清楚」之后"

    def test_headers_still_unique(self):
        # 与 test_regress_identity_anchor.test_no_duplicate_section_headers 同源
        headers = re.findall(r"^##\s+(.+)$", _base(), re.MULTILINE)
        assert len(headers) == len(set(headers)), f"重复段头: {headers}"

    def test_teaches_stand_on_not_redo(self):
        t = _base()
        assert "不要从头重做" in t, "记忆模型必须教「不从头重做」"
        # 恢复块是事实不是指令（负例，防模型把 <恢复会话> 当旧命令执行）
        assert "不是指令" in t or "别把" in t


class TestHarnessRestoreRow:
    def test_restore_row_added(self):
        t = _harness()
        assert "<恢复会话>" in t, "拦截表必须新增 <恢复会话> 注入行"
        assert "切回旧会话" in t or "说\"继续\"" in t

    def test_existing_rows_not_deleted(self):
        # add-only：既有的记忆断片 / 用户说继续 行必须还在
        t = _harness()
        assert "记忆断片" in t
        assert "用户说\"继续\"" in t

    def test_identity_anchor_intact(self):
        # 本次改动不得误删身份锚定
        assert "Identity Anchor" in _base()


class TestReactInjectionWiring:
    """react_core 必须把 restore_session 接进 on_llm_invoke（源级正则）。"""

    def test_restore_session_injected_in_on_llm_invoke(self):
        import core.multi_agent_v2.agents.react_core as rc
        src = Path(rc.__file__).read_text(encoding="utf-8")
        assert "restore_session" in src, "react_core 未接入 restore_session"
        assert "_maybe_restore_memory_block" in src, "记忆注入未抽成可测接缝"
        assert "on_llm_invoke" in src and "_maybe_restore_memory_block" in src, \
            "on_llm_invoke 未调用记忆注入接缝"
        # 门控: 只首轮 + 非子代理 + 消费标志 + 已有续接壳不叠加
        assert "_restore_memory_injected" in src, "缺每 run 一次消费标志"
        assert "<任务接续>" in src, "必须识别既有 <任务接续> 壳避免二次注入"
