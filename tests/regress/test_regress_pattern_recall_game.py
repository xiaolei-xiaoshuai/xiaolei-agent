"""P1: /orchestrate 自动分类 — 游戏类任务必须命中 ③（DAG 场景，设计→并行实现模块→集成）。
路由：任务文本含游戏词 → _match_game_task 返回 True → _llm_write_workflow 直接设 matched_pattern="③"。

修法: 原 ⑩ 游戏专用 pattern 已删除，游戏关键词重定向到 ③（复杂 DAG 拓扑）。
现已确认：游戏开发本质是 DAG 场景（设计→并行实现各模块→集成），因此关键词自动命中 ③。

守卫: 不打真 LLM，只锁"任务含游戏词 → 命中 ③"的确定性路径 + 源码描述词。

引用: _match_game_task 现在直接在 _llm_write_workflow 的分支里 set matched_pattern = "③"。
"""

import re
from pathlib import Path

SRC = Path(__file__).parent.parent.parent / "cli" / "handlers" / "chat_handler.py"


def _src() -> str:
    return SRC.read_text(encoding="utf-8")


def _match(task: str) -> bool:
    from cli.handlers.chat_handler import ChatHandler

    return ChatHandler._match_game_task(task)


class TestPatternRecallGameTerms:
    def test_game_terms_in_keyword_list(self):
        """游戏关键词表 (_GAME_TASK_KEYWORDS) 必须含 植物大战僵尸 等召回词。"""
        from cli.handlers.chat_handler import ChatHandler
        kw = ChatHandler._GAME_TASK_KEYWORDS
        for term in ("贪吃蛇", "打砖块", "俄罗斯方块", "植物大战僵尸"):
            assert term in kw, f"游戏词表缺召回词 '{term}'"

    def test_game_task_prefix_selects_3(self):
        """确定性前置: 任务文本含游戏词 → 命中 ③（_match_game_task 返回 True）。"""
        for task in ("做一个贪吃蛇小游戏", "写个打砖块", "俄罗斯方块网页版", "植物大战僵尸"):
            assert _match(task), f"{task!r} 应命中游戏词表（确定性 ③）"

    def test_non_game_task_not_forced_3(self):
        """负向对照: 普通代码任务不被游戏词表误判。"""
        for task in ("写一个 Python 爬虫脚本", "分析当前项目架构", "搜索百度热搜"):
            assert not _match(task), f"{task!r} 不应命中游戏词表"

    def test_llm_classification_prompt_lists_2_patterns(self):
        """LLM 分类 prompt 只列 ①/③ 两种，不再提 ⑩ 游戏专用。"""
        src = _src()
        # 找到 pattern_match_prompt 那段
        m = re.search(r'pattern_match_prompt.*?任务[:：]', src, re.DOTALL)
        assert m, "源码里找不到 LLM 分类 prompt"
        prompt_text = m.group(0)
        assert "①" in prompt_text, "分类 prompt 必须含 ①"
        assert "③" in prompt_text, "分类 prompt 必须含 ③"
        # 已删除的 ⑩ 不应出现在分类 prompt 中
        assert "⑩" not in prompt_text, "分类 prompt 不应含已删除的 ⑩"