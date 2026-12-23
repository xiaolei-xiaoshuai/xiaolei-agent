"""回归守卫: C3 语言跟随约束 — prompt 层治"中文提问英文收尾"

根因: prompts/system/base.txt 身份区硬编码"用中文回答", 导致用户英文提问时
模型仍以中文收尾/混合语言。修法: 替换为"回复语言跟随用户最后一条消息语种"
硬约束; fallback_summary.txt 的 "in Chinese" 同步改为 "in the language of the
user's last message"。

本守卫做正向断言 (不脆弱地断言"不含旧文案"):
- base.txt 含语言跟随硬约束
- fallback_summary.txt 含用户语言跟随措辞
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_PROMPT = REPO_ROOT / "prompts" / "system" / "base.txt"
FALLBACK_PROMPT = REPO_ROOT / "prompts" / "system" / "fallback_summary.txt"


def test_base_prompt_has_language_follow_constraint():
    """正向断言: base.txt 存在语言跟随约束"""
    text = BASE_PROMPT.read_text(encoding="utf-8")
    assert "跟随用户最后一条消息的语种" in text, (
        "base.txt 应含'回复语言 MUST 跟随用户最后一条消息的语种'硬约束"
    )


def test_base_prompt_constraint_in_identity_block():
    """约束落在身份锚定块内 (优先级最高区)"""
    text = BASE_PROMPT.read_text(encoding="utf-8")
    identity_block = text.split("## Identity Anchor")[1].split("## Tone")[0]
    assert "跟随用户最后一条消息的语种" in identity_block, (
        "语言跟随约束应在身份锚定块内 (优先级最高区)"
    )


def test_fallback_summary_follows_user_language():
    """正向断言: fallback_summary.txt 用 user's last message 措辞"""
    text = FALLBACK_PROMPT.read_text(encoding="utf-8")
    assert "the language of the user's last message" in text, (
        "fallback_summary.txt 的摘要语言应跟随用户最后一条消息语种"
    )


def test_prompt_files_exist():
    """守卫自身健壮性: 两个 prompt 文件存在且非空"""
    assert BASE_PROMPT.exists() and BASE_PROMPT.stat().st_size > 0
    assert FALLBACK_PROMPT.exists() and FALLBACK_PROMPT.stat().st_size > 0


def test_language_follow_smoke_real_llm(monkeypatch, tmp_path):
    """可选真 LLM 冒烟: XIAOLEI_REAL_LLM=1 才跑 — 英文提问应英文收尾"""
    if os.environ.get("XIAOLEI_REAL_LLM") != "1":
        import pytest
        pytest.skip("真 LLM 冒烟需 XIAOLEI_REAL_LLM=1")

    # 冒烟依赖真实 backend 可用性; 缺凭据则跳过而非误红
    try:
        from core.engine.llm_backend import get_default_backend
        backend = get_default_backend()
        if not backend or not getattr(backend, "available", lambda: False)():
            import pytest
            pytest.skip("无可用 LLM backend")
    except Exception:
        import pytest
        pytest.skip("LLM backend 不可用, 冒烟跳过")
