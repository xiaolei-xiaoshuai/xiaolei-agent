"""回归守卫: JS 编排 HTML 产物路径提取 (2026-11-23 建, 2026-11-27 迁移).

## 2026-11-23 原始守卫

本文件原守两条:
  1. `check_html_runtime_assets` (workflow_contract) — 核验实际落盘 HTML 引用的本地
     资源 (.js/.css/图片) 是否真实存在, 治「JS 编排间歇性网页打不开」(脚本声明要写但
     运行时因 429/超时/被 kill 没写出)。
  2. `_extract_html_paths_from_script` (js_workflow) — 从编排脚本里提取 .html 产物路径。

## 2026-11-27 迁移 (工具面瘦身批, 语义变更)

**工具面瘦身批把 `check_html_runtime_assets` 这条门禁整体回滚删除了** (与 F9b shell
重定向写证据同批减法), 函数不再存在, 故其 13 例守卫随之退役 —— 这是「代码语义变更时
迁移并注明」, 不是误删, 也非丢守卫: 门禁本体 (函数 + 接线) 已被有意拿掉, 守着它的
断言无处可依。

本文件现只保留对**仍在生产链路上**的 `_extract_html_paths_from_script` 的 4 例守卫
(js_workflow.py 落盘前仍调用它提取 HTML 路径)。

> 若日后重新启用运行时资源核验门禁, 需同时恢复 `check_html_runtime_assets` 并重建此处
> 退役的 13 例 (原用例: 缺失 JS/CSS 报出 / 已存在不报 / URL 与绝对路径跳过 / 子目录相对
> HTML 解析 / query/hash 剥离 / 多缺失全报 / 无资源引用与空 HTML 放行 / ~ 展开 / 缺文件跳过)。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.workflow.js_workflow import (  # noqa: E402
    _extract_html_paths_from_script,
)


# ── _extract_html_paths_from_script ──────────────────────────────────


def test_extracts_html_paths():
    """从 agent() 调用参数里提取 .html 产物路径。"""
    script = """
export default async function() {
  await agent({label: "integrate", prompt: "写入 ~/Desktop/game.html"});
}
"""
    paths = _extract_html_paths_from_script(script)
    assert len(paths) == 1, paths
    assert paths[0].endswith("game.html"), paths


def test_ignores_non_html():
    """.js / .md 产物不进 HTML 路径列表。"""
    script = """
export default async function() {
  await agent({label: "engine", prompt: "写入 ~/Desktop/engine.js"});
  await agent({label: "design", prompt: "写入 ~/Desktop/design.md"});
}
"""
    assert _extract_html_paths_from_script(script) == []


def test_dedupes_and_preserves_order():
    """同一 HTML 路径出现多次只保留一条，保序。"""
    script = """
export default async function() {
  await agent({label: "a", prompt: "写入 ~/Desktop/index.html"});
  await agent({label: "b", prompt: "确认 ~/Desktop/index.html 已存在"});
  await agent({label: "c", prompt: "写入 ~/Desktop/other.html"});
}
"""
    paths = _extract_html_paths_from_script(script)
    assert len(paths) == 2, paths
    assert paths[0].endswith("index.html"), paths
    assert paths[1].endswith("other.html"), paths


def test_empty_script_returns_empty():
    """空脚本/无 agent 调用 → 空列表，不抛。"""
    assert _extract_html_paths_from_script("") == []
    assert _extract_html_paths_from_script("export default async () => { log('x'); }") == []
