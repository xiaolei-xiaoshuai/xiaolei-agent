"""守卫: 切进旧会话后,"提问"不能被当成"继续干活"。

## 怎么发现的 (2026-10-20 真机实测)

```
/switch 1b9a6925                     # 切进"搜索百度热搜"那条 (结尾助手说了下一步选项)
你刚刚完成了什么样的任务？不要调用任何工具，就根据上面的对话回答。
  ✓ 明白，那我先把选项1"刷新为今天（2026-10-20）的数据"直接做掉…   ← 自己把选项当新指令
  ✓ 获取到 51 条热搜/榜单数据…            fetch_url 重抓一遍
  ✓ 报告文件已经完整存在…                 read_file
  ✓ read_file ×2 …                       同一个 html 连读
  ⚠️ 循环检测：… 已被读取 5 次无写入，强制停止
```

结果: **一句回答都没有**, 只留下 4 条工具流水 + 被护栏按停。

## 根因

注入的 `<之前的对话>` 块只写了"接着它继续, 不要当成全新任务重做" —— 这鼓励模型
把**上一轮结尾的"下一步：1./2."**当成用户这次的新指令, 而不是回答"我做了什么"。

## 修法

块尾加上意图分流: 提问 → 直接用上面的记录回答, 不重跑、不把旧选项当新指令;
只有明确说"继续/接着做/把剩下的做完"才继续执行。
"""

from unittest.mock import MagicMock

from cli.handlers import chat_handler as ch


def _cli(history):
    c = MagicMock()
    c.session_id = "1b9a6925f502"
    c.user_id = "u"
    c.chat_history = list(history)
    return c


_HISTORY_WITH_TRAILING_OPTIONS = [
    {"role": "user", "content": "搜索百度热搜"},
    {"role": "assistant",
     "content": "任务已完成：报告已生成。\n下一步：\n1. 刷新为今天（2026-10-20）的数据\n2. 增加分类分析"},
]


def test_question_intent_is_spelled_out():
    """注入块必须明确: 提问 → 直接答, 不要重跑任务, 别把旧选项当新指令。"""
    block = ch._prior_conversation_block(
        _cli(_HISTORY_WITH_TRAILING_OPTIONS),
        "你刚刚完成了什么样的任务？不要调用任何工具",
    )
    assert "<之前的对话>" in block
    # 意图分流的两条分支都要在
    assert "提问" in block, "必须点名'提问'这种意图"
    assert "不要重新执行任务" in block, "提问时不许重跑任务"
    assert "选项" in block and "新指令" in block, "旧结尾的'下一步选项'不能被当新指令"
    assert "继续" in block, "仍要保留'明确说继续才继续'的分支"
    # 2026-10-20 真机二次: 模型把回答塞进 update_goal(reason=...) 就结束, 正文一个字没写
    # → 用户只看到 "❌ 执行失败"。纯问答必须直接在正文里答, 不许拿完成声明当回答。
    assert "回复正文" in block, "必须要求直接写在回复正文里"
    assert "update_goal" in block, "必须点名禁止用 update_goal 代替回答"


def test_history_text_itself_survives():
    """加了意图说明, 不能把历史正文挤掉/截断错位。"""
    block = ch._prior_conversation_block(
        _cli(_HISTORY_WITH_TRAILING_OPTIONS), "你刚刚完成了什么样的任务？")
    assert "你: 搜索百度热搜" in block
    assert "刷新为今天" in block
    assert block.index("<之前的对话>") < block.index("</之前的对话>")


def test_continue_intent_still_supported():
    """用户明确说"继续"时, 注入块不能变成"只许回答、不许干活"。"""
    block = ch._prior_conversation_block(_cli(_HISTORY_WITH_TRAILING_OPTIONS), "继续")
    assert "把剩下的做完" in block or "接着做" in block
    assert "不要从头重做" in block


def test_question_is_explicitly_not_a_production_task():
    """提问必须带上"不要写文件/不要生成报告/不要保存"。

    真机根因 (2026-10-20): 历史里有"报告/HTML/文件"字样, 而 ReAct 的产出型判定
    是对**整段 task_description** 做关键词匹配 —— 提问被当成"要产出文件", 于是
    答完还被追着写交付物, 最后落 missing_deliverable / 空答案。
    这三个否定词同时命中 `_PROD_NEGATIONS`, 把误判掰回来。
    """
    block = ch._prior_conversation_block(
        _cli(_HISTORY_WITH_TRAILING_OPTIONS), "你刚刚完成了什么样的任务？")
    assert "不要写文件" in block
    assert "不要生成报告" in block
    assert "不要保存" in block


def test_continue_request_is_not_marked_no_file():
    """说"继续"时不许注入"不要写文件" —— 那会让续做任务被判成非产出型。"""
    block = ch._prior_conversation_block(_cli(_HISTORY_WITH_TRAILING_OPTIONS), "接着把剩下的做完")
    assert "不要写文件" not in block


def test_looks_like_question():
    assert ch._looks_like_question("你刚刚完成了什么样的任务？") is True
    assert ch._looks_like_question("结果是什么") is True
    assert ch._looks_like_question("有多少条") is True
    assert ch._looks_like_question("继续") is False
    assert ch._looks_like_question("接着把剩下的做完") is False
    assert ch._looks_like_question("帮我生成一个报告") is False
    assert ch._looks_like_question("") is False
