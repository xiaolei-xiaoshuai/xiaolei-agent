"""回归守卫: 身份锚定 prompt 块 (P0-3 Persona 泄漏).

根因 (2026-09-17 冒烟实测): CLI 问"你是谁" -> LLM 自报底层模型身份
"我是 Agnes, 由 Sapiens AI 开发", 小雷版小龙虾人设被覆盖。

修复位置: prompts/system/base.txt 顶部 "Identity Anchor (身份锚定)" 块
(每轮 system 复注, 优先级最高), 锚定身份 + 明令不报底层模型/厂商名。

守卫目标: 后续任何 base.txt 改动不得删掉身份锚定块或其关键约束。
"""
import re
from pathlib import Path


def _base_txt() -> str:
    p = Path(__file__).resolve().parents[2] / "prompts" / "system" / "base.txt"
    return p.read_text(encoding="utf-8")


class TestIdentityAnchor:
    def test_anchor_block_present(self):
        text = _base_txt()
        assert "Identity Anchor" in text, "base.txt 必须含 Identity Anchor 块"
        assert "小雷版编程助手" in text, "身份必须锚定到 小雷版编程助手"

    def test_no_leak_of_llm_vendor_names(self):
        """身份块必须明令禁止自报底层模型/厂商, 防止 Agnes/Sapiens 类泄漏"""
        text = _base_txt()
        # 身份锚定块里要有"绝不/不要 自报底层模型/厂商"的负向约束
        assert any(k in text for k in ("绝不", "不要", "不报", "no vendor", "不暴露")), \
            "身份块缺少负向约束(禁止自报底层身份)"

    def test_no_duplicate_section_headers(self):
        """结构断言: base.txt 各 "## " 段头不得重复 (防止旧 'Think before acting' 类重复残留)。"""
        text = _base_txt()
        headers = re.findall(r"^##\s+(.+)$", text, re.MULTILINE)
        assert len(headers) == len(set(headers)), f"发现重复段头: {headers}"
