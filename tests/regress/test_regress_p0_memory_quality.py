# tests/regress/test_regress_p0_memory_quality.py
"""P0②③ — MEMORY.md 高信号提炼 + Token 计量 + 账本去重接线 回归守卫

三个收尾项的守卫 (全部 hermetic, 不碰 ~/.xiaolei / 外网 / 真 LLM):

① 账本去重接线: react_core 的 4 处 assistant 最终回答落账已换成幂等
   _ledger_log_final_answer (内容变了才落), 旧式 4 处调用清零。
② Token 计量: StandardSessionDB.record_message 落 input/output token,
   缺省按内容估算, token_usage() 可聚合。
③ MEMORY.md 提炼: memory_distill.build_memory_md 策展 user_profile 高信号
   条目 + 封顶 ~2.8KB, 替代旧的 ~1183 行文件清单。
"""
from pathlib import Path

import core.multi_agent_v2.agents.react_core as rc_mod


class TestLedgerDedupWiring:
    """① 幂等落账接线 (静态守卫: 旧式 4 处调用必须清零)"""

    def test_legacy_calls_removed(self):
        src = Path(rc_mod.__file__).read_text(encoding="utf-8")
        assert '_ledger_log("assistant", ctx.final_answer' not in src, \
            "旧式 4 处直接落账必须清零, 改走幂等 helper"
        assert "def _ledger_log_final_answer" in src, "应有幂等 helper"
        assert src.count("_ledger_log_final_answer()") >= 4, "应接入 ≥4 个收尾出口"

    def test_helper_dedupes_by_content(self):
        """幂等语义: 同内容只落一次, 变化才再落 (复现 helper 的核心判定)"""
        # 直接复刻 helper 的判定逻辑做单元验证 (helper 是 run_react 闭包)
        class Ctx:
            final_answer = "A"
        ctx = Ctx()
        logged = []
        def guard():
            fa = str(getattr(ctx, "final_answer", "") or "")
            if not fa or fa == getattr(ctx, "_final_answer_ledgered", None):
                return
            logged.append(fa)
            ctx._final_answer_ledgered = fa
        for _ in range(4):
            guard()  # 同一 ctx, 同内容 4 次 → 只落 1 次
        assert len(logged) == 1, "同一 final_answer 4 次只应落 1 次"
        ctx.final_answer = "A2"
        guard()
        assert logged == ["A", "A2"], "内容变化应再落账 (精修不丢)"


class TestTokenMetering:
    """② record_message 记 token + token_usage 聚合"""

    def test_estimated_tokens_recorded(self, tmp_path):
        from core.memory.session_db_standard import StandardSessionDB
        db = StandardSessionDB(str(tmp_path / "conv.db"))
        db.record_message("s1", "user", "分析 deepseek-harness 项目架构")
        db.record_message("s1", "assistant", "报告已生成, 共 3 大模块")
        u = db.token_usage("s1")
        assert u["input_tokens"] > 0, "user 消息应计入 input token"
        assert u["output_tokens"] > 0, "assistant 消息应计入 output token"
        assert u["total_tokens"] == u["input_tokens"] + u["output_tokens"]

    def test_explicit_tokens_preferred(self, tmp_path):
        from core.memory.session_db_standard import StandardSessionDB
        db = StandardSessionDB(str(tmp_path / "conv2.db"))
        db.record_message("s1", "assistant", "x", input_tokens=100, output_tokens=50)
        u = db.token_usage("s1")
        assert u["input_tokens"] == 100 and u["output_tokens"] == 50, \
            "显式传真值应优先于估算"


class TestMemoryDistill:
    """③ MEMORY.md 高信号策展 + 预算封顶"""

    def _profile(self, tmp_path, uid, prefs=(), facts=()):
        from core.memory.user_profile import UserProfile
        prof = UserProfile(uid, base_dir=str(tmp_path))
        for p in prefs:
            prof.add_preference(p)
        for f in facts:
            prof.add_fact(f)
        return prof

    def test_curates_prefs_and_facts(self, monkeypatch, tmp_path):
        import core.memory.user_profile as up
        import core.memory.short_term_memory as stm
        import core.memory.memory_distill as md
        prof = self._profile(tmp_path, "u_q", prefs=["用户偏好简洁回答"],
                              facts=["项目用 Python 3.11"])
        monkeypatch.setattr(up, "get_user_profile", lambda uid: prof)
        monkeypatch.setattr(stm, "_user_dir", lambda uid, *a: tmp_path / "mem")
        out = md.build_memory_md("u_q")
        assert "用户偏好" in out and "简洁回答" in out
        assert "高频事实" in out and "Python 3.11" in out

    def test_no_material_placeholder(self, monkeypatch, tmp_path):
        import core.memory.user_profile as up
        import core.memory.short_term_memory as stm
        import core.memory.memory_distill as md
        monkeypatch.setattr(up, "get_user_profile", lambda uid: self._profile(tmp_path, "u_e"))
        monkeypatch.setattr(stm, "_user_dir", lambda uid, *a: tmp_path / "mem")
        out = md.build_memory_md("u_e")
        assert "暂无高信号认知条目" in out

    def test_budget_capped(self, monkeypatch, tmp_path):
        import core.memory.user_profile as up
        import core.memory.short_term_memory as stm
        import core.memory.memory_distill as md
        big = [f"事实条目 {i} 一些填充文字用来凑长度" for i in range(60)]
        prof = self._profile(tmp_path, "u_big", facts=big)
        monkeypatch.setattr(up, "get_user_profile", lambda uid: prof)
        monkeypatch.setattr(stm, "_user_dir", lambda uid, *a: tmp_path / "mem")
        out = md.build_memory_md("u_big")
        assert len(out.encode("utf-8")) <= 3200, "MEMORY.md 必须封顶 ~2.8KB, 不能回到 1183 行清单"
