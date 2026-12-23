"""RAG 默认关闭守卫 (2026-10-23)。

根因: 普通问答/代码/文件分析不需要联网检索，但 `on_llm_invoke` 默认会调
`_rag_query` 走 DuckDuckGo；受限网络下每次 10s 超时，且失败不置
`_rag_injected`，后续 LLM 步骤反复重试（实测 "1+1" 被拖到 166s）。

约定:
- 默认关闭，不发起任何联网检索；
- 只有显式 `XIAOLEI_ENABLE_RAG=1/true/yes/on` 才启用；
- 代码保留，方便以后接本地知识库。
"""
from __future__ import annotations

import inspect

import pytest

from core.multi_agent_v2.agents import react_core


def test_rag_disabled_by_default(monkeypatch):
    monkeypatch.delenv("XIAOLEI_ENABLE_RAG", raising=False)
    assert react_core._rag_enabled() is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_rag_enabled_explicitly(monkeypatch, value):
    monkeypatch.setenv("XIAOLEI_ENABLE_RAG", value)
    assert react_core._rag_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "", "  "])
def test_rag_other_values_stay_off(monkeypatch, value):
    monkeypatch.setenv("XIAOLEI_ENABLE_RAG", value)
    assert react_core._rag_enabled() is False


def test_on_llm_invoke_guards_rag_with_switch():
    """默认路径必须被开关拦住；防止以后把 guard 改回去。"""
    src = inspect.getsource(react_core.ReActCoreMiddleware.on_llm_invoke)
    assert "if _rag_enabled() and ctx.react_depth == 0" in src
    assert "elif _rag_enabled()" in src


def test_rag_query_is_still_available_for_opt_in():
    """只关默认路径，不删能力：显式开启时仍能走 `_rag_query`。"""
    assert hasattr(react_core.ReActCoreMiddleware, "_rag_query")
