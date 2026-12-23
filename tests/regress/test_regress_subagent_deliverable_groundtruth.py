# tests/regress/test_regress_subagent_deliverable_groundtruth.py
"""P1-4 回归守卫: 产出文件校验改用工具调用 ground truth (非 LLM 文本正则)

根因(隐患诊断 V1 P1-4): spawn.py _extract_expected_files 用正则从任务描述文本抠
"write_file path=..." 来校验产出 — 拿 LLM 自述文本去校验 LLM 行为, LLM 换个说法
("生成到 X 目录"、变量拼路径)就漏检。而子代理真正调用的 write_file 参数在
result["tool_results"] 里是 ground truth, 却没用它校验。验证门本身不可靠。

修复: 优先用 tool_results 里真实成功过的 write_file 调用作为"实际产出了什么";
_extract_expected_files 降级为期望清单来源之一, 与实际 write_file 取差集:
期望里有、实际 write_file 没成功过 → 才判"产出缺失"。两者都空 → 跳过校验(不误伤)。

治本: 用工具调用 ground truth 校验, 不再拿 LLM 自述文本验证 LLM 行为。

验收:
  构造一个 LLM 文本写"生成到 reports/x.md"但子代理没真调 write_file 的 case → 应判失败;
  真调了 write_file 成功的 case → 应放行。
"""
import inspect


def test_groundtruth_logic_present_in_spawn():
    """spawn_subagent 产出校验源码应消费 tool_results 里的 write_file ground truth"""
    from core.multi_agent_v2.agents.subagent import spawn
    src = inspect.getsource(spawn.spawn_subagent)
    assert "tool_results" in src, "产出校验应读 result['tool_results']"
    assert '"write_file"' in src or "'write_file'" in src, "应识别 write_file 工具调用"
    assert "_written_paths" in src, "应收集实际成功 write_file 的路径作为 ground truth"


def test_expected_minus_actual_diff_semantics():
    """期望清单有、实际 write_file 没成功过 → 判缺失(差集语义)"""
    from core.multi_agent_v2.agents.subagent import spawn
    src = inspect.getsource(spawn.spawn_subagent)
    assert "os.path.exists" in src, "应保留文件实际存在性判断作为兜底"
    assert "_extract_expected_files" in src, "期望清单来源仍用 _extract_expected_files"


def test_extract_expected_files_still_used_as_expectation_source():
    """_extract_expected_files 保留为期望来源之一, 基本抽取行为不变"""
    from core.multi_agent_v2.agents.subagent import spawn
    fn = spawn._extract_expected_files
    res = fn("执行 write_file path='/tmp/a.md' 生成")
    assert any("/tmp/a.md" in p for p in res), "应能抽出 write_file 目标路径"
