"""回归守卫 (2026-11-21): execute_shell.txt MUST 段含 "/tmp 临时脚本绝对路径 import" 硬规则。

现场: agent 反复 `cat > /tmp/engine_test.mjs` 后 `import './engine_chess.js'` 相对
导入 → 在 /tmp 下 MODULE_NOT_FOUND → 连败 3 次触发熔断。修法是提示词 MUST 硬规则
(不做沙盒内自动改写: 自动改写相对 import 风险大, 见报告说明)。

守卫断言:
  - MUST 段存在, 且含 /tmp + 绝对路径 + 相对 import 失败 (MODULE_NOT_FOUND) 语义
  - 含 ✅ 绝对 / ❌ 相对 两个例子
  - BAD EXAMPLE 段也点名该坑
"""
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent
_TXT = (_REPO / "prompts" / "tools" / "execute_shell.txt").read_text(encoding="utf-8")


def _must_section(text: str) -> str:
    start = text.find("MUST")
    assert start >= 0, "execute_shell.txt 缺 MUST 段"
    return text[start:]


class TestTmpScriptAbsoluteImportMust:
    def test_must_mentions_tmp_absolute_import(self):
        must = _must_section(_TXT)
        assert "/tmp" in must, "MUST 段必须点名 /tmp 临时脚本场景"
        assert "绝对路径" in must, "MUST 段必须要求绝对路径"
        assert "import" in must and "MODULE_NOT_FOUND" in must, (
            "MUST 段必须说明相对 import 会 MODULE_NOT_FOUND"
        )

    def test_must_has_yes_no_examples(self):
        must = _must_section(_TXT)
        must_lines = [ln for ln in must.splitlines() if "✅" in ln or "❌" in ln]
        yes = [ln for ln in must_lines if "✅" in ln and "import" in ln]
        no = [ln for ln in must_lines if "❌" in ln and "import" in ln]
        assert yes, "MUST 段缺 ✅ 绝对路径 import 例子"
        assert no, "MUST 段缺 ❌ 相对路径 import 例子"

    def test_bad_example_names_the_pitfall(self):
        bad_start = _TXT.find("BAD EXAMPLE")
        bad = _TXT[bad_start:_TXT.find("RETURN VALUE")]
        assert "/tmp/t.mjs" in bad and "MODULE_NOT_FOUND" in bad, (
            "BAD EXAMPLE 要点名 /tmp 相对 import 坑"
        )
