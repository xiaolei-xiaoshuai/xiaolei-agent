# tests/regress/test_regress_subagent_deliverable_materialize.py
"""回归: 子代理"只给正文不写文件"→ 由 spawn 代笔下盘, 不再判"未返回有效结果" (2026-10-22).

## 现场 (mini2 / mini3 连续两场)

子代理读完 12 个文件, 自己 `update_goal(complete)`, LLM 返回 **3656~3684 字 Markdown
报告正文**(`tool_calls=False`), 然后:

```
Stall guard: 已声明完成且有 295 字答案正文, 但零交付物 → 注入强制 write_file 指令 (1/1)
（下一轮: 模型又去 read_file services.py / app.py / utils.py, content_len=0）
Stall guard: round_gap=4 ... → pause
spawn: "子代理未返回有效结果"
```

结论: 强推指令**不保证**模型照做(Agnes 这条实测就是不听), 于是加一道确定性兜底 ——
spawn 在"任务成功 + 正文实质 + 期望文件不存在"时, 直接用子代理的正文落盘。

## 边界 (防写垃圾文件)

只代笔 **实质正文**: ≥150 字、不是 `⚠️` 告警、不是 `请求过于频繁` 占位、
不是 `[LLM_MOCK]`、不是原始 JSON chunk。其余仍按"交付物缺失"判失败。
且如实记 `metadata.deliverable_materialized` —— 不伪装成子代理调过 write_file。
"""

import inspect

from core.multi_agent_v2.agents.subagent import spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.spawn import _materializable_report_text

_REPORT = (
    "# gateway 目录模块分析\n\n"
    "## 入口/配置层\n"
    "| 模块 | 职责 |\n|---|---|\n"
    "| `config.py` | GatewayConfig 数据类 (bind/port/host) |\n"
    "| `service.py` | GatewayService 生命周期 start/stop |\n\n"
    + "路由层 5 个模块互相独立, 均由 lifespan 注册; 异常统一走 exceptions.py。\n" * 4
)


# ── 允许代笔的情形 ──

def test_markdown_report_is_materializable():
    out = _materializable_report_text(_REPORT)
    assert out.startswith("# gateway 目录模块分析")
    assert len(out) > 150


def test_plain_long_text_is_materializable():
    assert _materializable_report_text("结论：" + "这个模块负责请求转发。" * 20)


# ── 拒绝代笔的情形 ──

def test_short_text_rejected():
    assert _materializable_report_text("已完成分析。") == ""


def test_warning_placeholder_rejected():
    assert _materializable_report_text(
        "⚠️ 你声明任务完成，但系统中没有交付物写入记录。" + "补足到 200 字。" * 20
    ) == ""


def test_rate_limit_placeholder_rejected():
    assert _materializable_report_text("请求过于频繁，请稍后再试" + "x" * 300) == ""


def test_llm_mock_rejected():
    assert _materializable_report_text("[LLM_MOCK] 系统正在处理您的请求..." + "x" * 300) == ""


def test_raw_json_chunk_rejected():
    assert _materializable_report_text(
        '{"choices": [{"message": {"content": ""}}], "pad": "' + "x" * 300 + '"}'
    ) == ""


def test_empty_rejected():
    assert _materializable_report_text("") == ""
    assert _materializable_report_text(None) == ""


# ── 接线: 缺失分支必须走代笔 ──

def test_spawn_missing_branch_uses_materializer():
    src = inspect.getsource(spawn_mod)
    assert "_materializable_report_text(output)" in src, (
        "交付物缺失分支必须尝试用正文代笔下盘, 否则 mini3 的 3.6k 字报告又被扔掉"
    )
    assert "deliverable_materialized" in src, "代笔必须如实标记, 不许伪装成子代理写过"
