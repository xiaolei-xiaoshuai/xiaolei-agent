"""回归守卫: 决策点提示词契约模块 decision_points.txt (2026-11-07, 方案A 正主)。

## 根因

「方案选择」弹窗链路 (DecisionPointMiddleware → <warnings> 指令 → LLM 编号方案 →
parse_numbered_options → ctx.clarification_options → CLI select_option 弹窗) 中段全绿,
但**系统提示词里零行为契约** — 检测器 5 个触发点 (工具连挂≥2 / 同参重复≥2 / 犹豫词 /
全工具不可用 / 决策词) 全是事后检测, 真 LLM 行为稍偏 (没失败、没犹豫词、回复 >500 字)
就全漏 → LLM 自决闷头执行或反问开放问题 → 弹窗从不出现 (用户实测"试了几次都不成功")。

## 修法 (本文件钉住的行为)

1. `prompts/system/decision_points.txt` 新建 (~14 行, 风格对齐 explore_discipline.txt):
   - 路径抉择 / 工具连挂 / 同参重复 → MUST 停下, 给 ≥2 个编号方案让用户挑, 不替用户自决;
   - 编号行 MUST 写成 "1. 方案…" 形式 (与 parse_numbered_options 正则
     ^\\s*(\\d{1,2})[.、)]\\s*(\\S.*)$ 对齐 — 弹窗能弹出的硬前提);
   - 结尾不加开放问句。
2. `react_core.on_llm_invoke` 模块表共享区 append "decision_points" — 两个分支 (base /
   personality) 都常驻; system 每轮 LLM 调用都重组 → 压缩后天然保留 (L0-L4 压缩只动历史)。
3. 500 字门放宽 500→2000 的守卫迁移在同族 test_regress_decision_point_option_popup.py。
"""

import inspect
import os

from core.multi_agent_v2.prompts.builder import PromptBuilder

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROMPTS_ROOT = os.path.join(REPO_ROOT, "prompts")
MODULE_REL = "prompts/system/decision_points.txt"


def _read(rel: str) -> str:
    with open(os.path.join(REPO_ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestDecisionPointsModule:
    def test_module_file_exists_nonempty(self):
        txt = _read(MODULE_REL)
        assert len(txt.strip()) > 0, "decision_points.txt 不存在或为空"

    def test_no_deciding_for_user(self):
        """契约核心: 路径抉择时 MUST 停下, 不替用户做选择。"""
        txt = _read(MODULE_REL)
        assert "不替用户做选择" in txt, "缺「不替用户做选择」语义 — 契约退化成建议"

    def test_numbered_format_contract(self):
        """编号行形式契约: LLM 产出的编号行必须满足 parse_numbered_options 正则。"""
        txt = _read(MODULE_REL)
        assert "1. 方案" in txt, "缺编号行形式要求 ('1. 方案…') — 弹窗无法解析"
        assert "结尾不要追加其它开放问句" in txt, "缺「结尾不加开放问句」— 开放问句会稀释选择权"

    def test_failure_and_repeat_triggers(self):
        """两个既有检测器场景在提示词层面也有对应条款 (静态契约兜住检测器漏检)。"""
        txt = _read(MODULE_REL)
        assert "连续失败 2 次以上" in txt or "连续失败 ≥2 次" in txt
        assert "同参数" in txt or "相同参数" in txt

    def test_option_body_is_numbered_line(self):
        """2026-11-07 加强: 编号行本体即方案, 禁止「正文展开、结尾才放编号清单」倒置 —
        实跑现场 LLM 把方案写进 ## 标题, 结尾编号清单是追问, 弹窗 label 会取错。"""
        txt = _read(MODULE_REL)
        assert "编号行本体即方案" in txt, "缺「编号行本体即方案」条款 — 弹窗解析源会漂到追问清单"

    def test_loaded_into_assembled_system(self):
        """主代理 system = assemble_system(['base', 'decision_points']) — 契约必须真的在里面。"""
        builder = PromptBuilder(root_dir=PROMPTS_ROOT)
        system = builder.assemble_system(["base", "decision_points"])
        assert "决策点" in system
        assert "1. 方案" in system

    def test_wired_into_react_module_table(self):
        """接线烟测: react_core 的模块表构建路径引用 "decision_points" (防接线被悄悄拆掉)。"""
        import core.multi_agent_v2.agents.react_core as react_core
        src = inspect.getsource(react_core)
        assert '"decision_points"' in src, "decision_points 未接进 react_core 模块表 — 契约不生效"

    def test_module_stays_compact(self):
        """体量护栏: 常驻模块 ≤30 非空行 (token 纪律, 防再涨肥 base 的同类事故)。"""
        lines = [l for l in _read(MODULE_REL).splitlines() if l.strip()]
        assert len(lines) <= 30, f"契约模块 {len(lines)} 非空行超 30 行护栏"
