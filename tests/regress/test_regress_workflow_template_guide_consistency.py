"""回归: 生成期材料（模板 × guide）口径一致 —— P1-1 五处互搏 + P0-2 节点 spec 自包含。

## 现场

`/orchestrate` 生成 JS workflow 前喂给 LLM 的材料 = `workflow_contract.WORKFLOW_CONTRACT_GUIDE`
（6 条红线）+ `workflows/.workflow_prompt_template.md`（pattern 模板）+ `chat_handler` 的
pattern 分类/order_rule。材料自身 5 处互相矛盾（LLM 走哪条全凭手感，产出质量掉）：

① guide 红线①「单个词 label」 vs 模板「流程图层次规则」第 5 条「label 格式 "阶段名：具体任务"」
   —— normalize_label 本就把空格/下划线/横线剥掉再比，冒号格式是错的；
② 示例 ③ 末尾 `return ctx["集成"]` 违反模板自己「永远 return 非空对象」的规则（节点被跳过时
   整条编排"完成但无输出"）；
③ 示例 ① 的 agent 一个 write_file 目标路径都不写，违反 guide 红线⑤「每个 agent prompt 必须
   写产物文件路径，完成门只认 write_file 落盘」；示例 ③ 的 DESIGN.md 还不带 label 前缀
   （违反红线②，.md 文件名必须含 agent label）；
④ 模板「并发强制规则」第 2 条「独立模块必须并行，禁止写成 await agent() 串联」与
   chat_handler._pattern_order_rule_rule 的串行口径（③/串行/迭代/→验证 类任务「有数据依赖的
   步骤必须串行」）打架 —— 只在模板侧修，order_rule 是 chat_handler 的单一来源（勿动）；
⑤ 模板「第一步」段尾「匹配不到才自由生成且必须并行、禁止纯串行」的绝对化串行断言同④打架。

P0-2：缺「节点任务书自包含」规则 —— 每个 agent() 的 prompt 必须写清三段
（读哪个文件 / 写哪个文件 / 什么算完），模板 + guide 都要钉死；prompt 层约束，不加 lint 硬拒收。
顺带：快速匹配表加「≤2 个独立节点不必建 DAG/parallel」的拆分判断行。

## 守卫（机器可查，读两份文件字符串，不跑 LLM）

- 示例 ③ 不再裸 `return ctx[...]`，非空对象写法在位
- 模板 label 规则旧冒号格式串消失、单词口径在位
- ①③ 示例的 agent prompt 出现 write_file 目标路径（文件名带 label 前缀）
- 「读/写/什么算完」三要素规则在模板 + guide 都在位
- 「≤2 节点不建 DAG」行在位
- 并发规则新口径「有数据依赖的步骤必须串行」在位、旧绝对化串消失
"""
import re
from pathlib import Path

from core.multi_agent_v2.workflow.workflow_contract import WORKFLOW_CONTRACT_GUIDE

TEMPLATE_PATH = Path(__file__).resolve().parents[2] / "workflows" / ".workflow_prompt_template.md"


def _tpl() -> str:
    return TEMPLATE_PATH.read_text(encoding="utf-8")


class TestReturnNonEmptyObject:
    """② 示例 ③ 的 return 必须是非空对象（照抄模板 $dag 说明里的正确写法）。"""

    def test_bare_ctx_return_gone(self):
        assert not re.search(r"return\s+ctx\[", _tpl()), (
            "示例 ③ 仍有裸 return ctx[...] —— 节点被跳过时整条编排完成但无输出"
        )

    def test_nonempty_object_return_present(self):
        assert "return { result: ctx[\"集成\"] ?? \"（集成节点被跳过，见日志）\" }" in _tpl()

    def test_rule_still_advertised(self):
        # $dag 说明里「永远 return 非空对象」的规则文本保留
        assert "非空对象" in _tpl()


class TestLabelRule:
    """① label 口径统一到 guide 的单词 label（模板冒号格式是错的，删掉）。"""

    def test_old_colon_format_gone(self):
        assert "阶段名：具体任务" not in _tpl()

    def test_single_word_rule_present(self):
        assert "label 用单个词" in _tpl()
        assert "层级信息放" in _tpl() and "phase" in _tpl()

    def test_guide_single_word_criterion(self):
        assert "单个词、不含空格" in WORKFLOW_CONTRACT_GUIDE


class TestExampleWriteFilePaths:
    """③ 示例 ①③ 的每个 agent prompt 必须写清 write_file 目标路径（红线⑤）。"""

    def test_example1_collectors_write_files(self):
        tpl = _tpl()
        for name in ("百度_搜索结果.md", "微博_搜索结果.md", "知乎_搜索结果.md"):
            assert name in tpl, f"示例 ① 收集 agent 缺 write_file 目标路径 {name}"

    def test_example1_final_agent_writes_report(self):
        assert "综合对比_report.html" in _tpl()

    def test_example3_design_md_label_prefixed(self):
        # DESIGN.md 不带任何 agent label → 红线②违规；改成带 label 前缀
        tpl = _tpl()
        assert "DESIGN.md" not in tpl
        assert "架构设计_design.md" in tpl

    def test_example3_module_paths_still_explicit(self):
        tpl = _tpl()
        for name in ("src/engine.js", "src/ui.js", "index.html"):
            assert name in tpl


class TestThreeElementSpec:
    """P0-2 节点任务书自包含：读/写/什么算完 三要素，模板 + guide 都在位（prompt 层，不进 lint）。"""

    def test_template_three_elements(self):
        tpl = _tpl()
        assert "读哪个" in tpl and "写哪个" in tpl and "什么算完" in tpl

    def test_guide_three_elements(self):
        guide = WORKFLOW_CONTRACT_GUIDE
        assert "读哪个" in guide and "写哪个" in guide and "什么算完" in guide

    def test_guide_marks_prompt_layer_not_lint(self):
        # 明确「不做机器校验」——避免 LLM 误以为多了一条硬门禁
        assert "不做机器校验" in WORKFLOW_CONTRACT_GUIDE


class TestSmallTaskNoDag:
    """拆分判断：≤2 个独立节点不必建 DAG/parallel（接缝税大于并行收益）。"""

    def test_small_task_row_present(self):
        tpl = _tpl()
        assert "≤ 2 个独立节点" in tpl
        assert "不必建 DAG/parallel" in tpl

    def test_seam_tax_rationale_present(self):
        assert "接缝税" in _tpl()


class TestConcurrencyRuleAlignment:
    """④⑤ 并发口径与 chat_handler 串行规则对齐：数据依赖串行、无依赖才并行。"""

    def test_new_serial_criterion_present(self):
        assert "有数据依赖的步骤必须串行" in _tpl()

    def test_old_absolute_ban_gone(self):
        tpl = _tpl()
        assert "禁止写成" not in tpl, "旧绝对化串「禁止写成 await agent() 串联」必须消失"
        assert "禁止纯串行" not in tpl, "「第一步」段尾的禁止纯串行断言必须改写"


if __name__ == "__main__":
    import sys

    sys.exit(__import__("pytest").main([__file__, "-v"]))
