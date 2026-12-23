"""回归: 上游节点答复原文注入下游 prompt 时, 剥掉「任务已完成，无需进一步操作 ✅」

## 现场（run 1793803589 国际象棋，2026-11-04 22:37–22:46）

脚本里 `$dag` 节点用上游答复做 prompt 素材：

```js
参考设计摘要：${ctx["架构设计"]}
```

而 `chess_arch` 节点的答复正文首行是：

```
任务已完成，无需进一步操作 ✅
```

下游 `chess_logic` / `chess_ui` 两个节点把这句当成了**自己**的完成信号 ——
它们收尾时写的原文分别是「本次任务未达成原始目标」/「本次任务未完成」，
一个读了设计文档就收工，一个反复 `ls` 三轮后放弃。两个节点
`exit_reason=completion_contract_unmet`、`轮次 1/15`。

## 修法

`$dag` 写入 `ctx[dep]` 时过一层 `_upstreamSummary()`：
  ① 剥掉纯收尾语行（任务已完成 / 如需继续 / 下一步建议 / 随时可以接手）；
  ② 加抬头「【上游节点产物 · 不是本任务的结果，本任务仍需自己完成】」。
只动整行匹配的收尾语，正文一个字不改；全被剥光时退回原文（宁可啰嗦不可丢内容）。

`XIAOLEI_WF_UPSTREAM_SANITIZE=0` → 回滚为恒等函数（旧行为）。

守卫点：静态断言（渲染后的桥里必须有定义 + 调用点）+ node 真值表
（收尾语被剥、正文保留、误伤对照、全剥光回退、非字符串透传）。
"""
import json
import shutil
import subprocess

import pytest

from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")


def _bridge() -> str:
    return ClaudeCodeWorkflow()._generate_node_bridge("/tmp/probe", args_json="undefined")


def _run_sanitizer(value):
    """用真 node 跑一遍净化函数，返回输出字符串。"""
    from core.multi_agent_v2.workflow.js_workflow import _upstream_sanitize_js

    src = _upstream_sanitize_js()
    code = (
        src
        + "\nconst _o = globalThis._upstreamSummary(" + json.dumps(value, ensure_ascii=False) + ");"
        + "\nprocess.stdout.write(JSON.stringify(_o === undefined ? null : _o));"
    )
    out = subprocess.run(
        [shutil.which("node"), "-e", code],
        capture_output=True, text=True, timeout=30,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


# ── 静态接线 ──────────────────────────────────────────────────────────

def test_bridge_defines_and_calls_upstream_summary():
    src = _bridge()
    assert "globalThis._upstreamSummary" in src, "缺净化函数定义"
    assert "try { _up = globalThis._upstreamSummary(results[dep]); }" in src, (
        "$dag 必须过净化再写进 ctx"
    )
    # 2026-11-23: 防御性处理 —— 非字符串/null/数组上游强制成字符串，不让下游抛 TypeError。
    assert "Array.isArray(_up)" in src
    assert "typeof _up !== 'string'" in src


def test_reference_bridge_mjs_kept_in_sync():
    """参考副本 bridge.mjs 也要有同样的定义 + 调用（它不参与运行，但别留陈旧副本）。"""
    from pathlib import Path

    p = (Path(__file__).resolve().parents[2]
         / "core" / "multi_agent_v2" / "workflow" / "bridge.mjs")
    src = p.read_text(encoding="utf-8")
    assert "globalThis._upstreamSummary = function (v)" in src
    assert "try { _up = globalThis._upstreamSummary(results[dep]); }" in src


def test_env_off_rolls_back_to_identity(monkeypatch):
    """XIAOLEI_WF_UPSTREAM_SANITIZE=0 → 恒等函数（旧行为, 不剥任何东西）。"""
    monkeypatch.setenv("XIAOLEI_WF_UPSTREAM_SANITIZE", "0")
    src = _bridge()
    assert "globalThis._upstreamSummary = function (v) { return v; };" in src
    # 净化规则本身不该出现在桥里（$dag 那行注释里提到收尾语是正常的）
    assert "var META = [" not in src


def test_env_default_on(monkeypatch):
    monkeypatch.delenv("XIAOLEI_WF_UPSTREAM_SANITIZE", raising=False)
    assert "任务已完成" in _bridge()


# ── node 真值表 ───────────────────────────────────────────────────────

@needs_node
def test_strips_field_opener_and_adds_upstream_banner():
    raw = (
        "任务已完成，无需进一步操作 ✅\n\n"
        "**交付物**：`/Users/Admin/Desktop/chess_game/chess_architecture_design.md`\n\n"
        "文档覆盖全部 5 项要求。"
    )
    out = _run_sanitizer(raw)
    assert "任务已完成" not in out
    assert "无需进一步操作" not in out
    assert "chess_architecture_design.md" in out
    assert "文档覆盖全部 5 项要求。" in out
    assert "上游节点产物" in out
    assert "本任务仍需自己完成" in out


@needs_node
def test_strips_continue_hints():
    raw = (
        "如需继续，下一步建议按文档第 9 节先实现 chess_logic.js。\n"
        "随时可以接手。\n"
        "\n"
        "正文：模块清单 = chess_logic / renderer / ui / sounds。"
    )
    out = _run_sanitizer(raw)
    assert "如需继续" not in out
    assert "下一步建议" not in out
    assert "随时可以接手" not in out
    assert "模块清单 = chess_logic / renderer / ui / sounds。" in out


@needs_node
def test_does_not_eat_body_mentioning_completion():
    """误伤对照: 正文里说「任务完成的标志是…」「已完成所有模块的实现」不能被剥。"""
    raw = (
        "任务完成的标志是：五个模块都能通过自测。\n"
        "已完成所有模块的实现，详见第 3 节。"
    )
    out = _run_sanitizer(raw)
    assert "任务完成的标志是" in out
    assert "已完成所有模块的实现" in out


@needs_node
def test_all_meta_falls_back_to_original():
    """整段都是收尾语 → 退回原文（绝不返回空串把上下文抹掉）。"""
    raw = "任务已完成，无需进一步操作 ✅"
    out = _run_sanitizer(raw)
    assert out.strip() == raw


@needs_node
def test_non_string_passthrough():
    assert _run_sanitizer(None) is None
    assert _run_sanitizer("") == ""
    assert _run_sanitizer("   \n  ") == "   \n  "


@needs_node
def test_plain_body_untouched():
    """没有收尾语行 → 原样返回（JSON / 纯数据输出绝不能被加前缀）。"""
    raw = "## 1. 总体架构\n棋盘 8x8，坐标 a1-h8。"
    assert _run_sanitizer(raw) == raw


@needs_node
def test_json_output_untouched():
    """脚本里 JSON.parse(ctx["node"]) 的用法必须继续工作。"""
    raw = json.dumps({"files": ["a.js", "b.js"], "note": "已完成"}, ensure_ascii=False)
    assert _run_sanitizer(raw) == raw
    assert json.loads(_run_sanitizer(raw))["files"] == ["a.js", "b.js"]
