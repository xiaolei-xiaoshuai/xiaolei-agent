"""回归: 超长会话回放必须保住"很早以前的结论"（2026-10-26 遗留项 3）。

现场:
    `-c` 只把上次会话**最近 6000 字**灌进新会话。长任务里关键结论往往在最前面
    (例如上次很早就算出 "答案 41", 之后几十步全是噪音), 于是新会话看得到一堆
    最近步骤, 却看不到结论 —— 续接"接得上"但"接不对"。

修法:
    `_compact_transcript` 改两级压缩:
      ① 尾部: 最近上下文原样保留 (占预算大头);
      ② 头部: 从更早部分摘"承重行"(第一条任务 + 结论/数字/已写入…)。
    总预算 `_TRANSCRIPT_MAX_CHARS` 不变。
"""
from core.memory import task_continuation as tc


def _long_session(early_conclusion: str, noise: int = 60) -> list:
    return [
        {"role": "user", "content": "把上次算出的那个数字加 1，写进 out.md"},
        {"role": "assistant", "content": early_conclusion},
        {"role": "tool", "name": "execute_shell", "content": "41"},
    ] + [
        {"role": "assistant", "content": f"第{i}步 读文件做噪音 " + "字" * 200}
        for i in range(noise)
    ] + [
        {"role": "assistant", "content": "继续处理最后一段噪音 " + "字" * 200},
    ]


class TestKeyConclusionSurvives:
    def test_early_conclusion_is_kept(self):
        body = tc._compact_transcript(_long_session("结论: 上次算出的数字是 41"))
        assert "41" in body, "很早以前算出的结论被整段裁掉了"
        assert "已省略" in body, "中段省掉了多少条要说明"

    def test_original_user_task_is_always_kept(self):
        body = tc._compact_transcript(_long_session("结论: 41"))
        assert "把上次算出的那个数字加 1" in body, "第一条(原始任务)必须保底保留"

    def test_written_file_fact_is_kept(self):
        body = tc._compact_transcript(
            _long_session("已写入 报告.md (2048 字符)，验证通过"))
        assert "已写入" in body
        assert "报告.md" in body

    def test_total_budget_unchanged(self):
        body = tc._compact_transcript(_long_session("结论: 41", noise=200))
        assert len(body) <= tc._TRANSCRIPT_MAX_CHARS + 200, (
            f"压缩后超预算: {len(body)}"
        )


class TestShortSessionUntouched:
    def test_short_session_is_verbatim(self):
        msgs = [
            {"role": "user", "content": "写个文件"},
            {"role": "assistant", "content": "好的, 已写入 out.md"},
        ]
        body = tc._compact_transcript(msgs)
        assert "已省略" not in body, "装得下就别压缩, 免得丢细节"
        assert "[用户] 写个文件" in body and "已写入 out.md" in body

    def test_empty_transcript_stays_empty(self):
        assert tc._compact_transcript([]) == ""
        assert tc._compact_transcript([{"role": "system", "content": "x"}]) == ""


class TestKeyLineHeuristic:
    def test_bare_number_tool_line_is_key(self):
        assert tc._is_key_line("[工具:execute_shell] [execute_shell] OK ⏎ 41")

    def test_pure_noise_is_not_key(self):
        assert not tc._is_key_line("[助手] 第7步 读文件做噪音 " + "字" * 100)

    def test_conclusion_wording_is_key(self):
        assert tc._is_key_line("[助手] 结论: 三层循环检测里第二层是死的")


class TestRepetitiveNoiseDoesNotEatBudget:
    """一堆 "已完成第 N 步" 不能把真正的结论挤出摘要预算 (2026-10-26 遗留项 2 加强)。"""

    def _session(self, progress: int = 30, tail_noise: int = 40) -> list:
        msgs = [{"role": "user", "content": "把上次那个数加 1 写进 out.md"}]
        msgs += [
            {"role": "assistant",
             "content": f"已完成第{i}步: 读了第{i}个文件 " + "字" * 120}
            for i in range(1, progress + 1)
        ]
        msgs.append({"role": "assistant", "content": "结论: 上次算出的数字是 41"})
        msgs += [
            {"role": "assistant", "content": f"后续噪音{i} " + "字" * 180}
            for i in range(tail_noise)
        ]
        return msgs

    def test_conclusion_survives_progress_spam(self):
        body = tc._compact_transcript(self._session())
        assert "41" in body, "同构进度行把结论挤掉了"

    def test_same_shape_lines_collapse_to_one(self):
        body = tc._compact_transcript(self._session())
        assert body.count("已完成第") <= 1, "同构噪音应该折叠成一条"

    def test_strong_beats_weak_when_budget_tight(self):
        """预算只够一条时, 结论(强)要压过进度行(弱)。"""
        msgs = [
            {"role": "user", "content": "干活"},
            {"role": "assistant", "content": "已完成第1步: 读了文件 " + "字" * 300},
            {"role": "assistant", "content": "结论: 答案是 41"},
        ] + [{"role": "assistant", "content": "噪音 " + "字" * 300} for _ in range(30)]
        body = tc._compact_transcript(msgs)
        assert "41" in body

    def test_shape_normalizes_digits(self):
        a = tc._line_shape("[助手] 已完成第 3 步: 读文件")
        b = tc._line_shape("[助手] 已完成第 9 步: 读文件")
        assert a == b, "数字不同但结构相同 → 视为同构"
