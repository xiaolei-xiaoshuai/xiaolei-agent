"""AssetOpsBench Integration — 用小雷版 agent 跑振动分析场景并评分

流程:
  1. 从 AssetOpsBench 加载 scenario（vibration_utterance.json）
  2. 用小雷版 agent ReAct 核心回答每个 question
  3. 保存 trajectory 到临时目录（AssetOpsBench 格式）
  4. 用 AssetOpsBench 的 llm_judge scorer 评分
  5. 输出 EvalReport 摘要

运行:
  pytest tests/v2/test_assetops_benchmark.py -v -s
  XIAOLEI_REAL_LLM=1 pytest tests/v2/test_assetops_benchmark.py -v -s
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import List, TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from evaluation.models import PersistedTrajectory, Scenario
    from evaluation.scorers import get as get_scorer

# AssetOpsBench 路径
AOBENCH_SRC = Path("/Users/leiyuxuan/Desktop/AssetOpsBench/src")
sys.path.insert(0, str(AOBENCH_SRC))

# 小雷版 agent 路径
REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(REPO))

from core.engine.llm_backend import GLMBackend
from core.multi_agent_v2.tools.tool_registry import get_tool_registry

# Import at runtime inside fixtures to avoid collection-time errors when AssetOpsBench not installed
HAS_EVALUATION = False
try:
    import evaluation
    HAS_EVALUATION = True
except ImportError:
    pass

pytestmark = pytest.mark.skipif(not HAS_EVALUATION, reason="AssetOpsBench evaluation module not installed")


# ════════════════════════════════════════════════════════════════
# Fixtures
# ════════════════════════════════════════════════════════════════


@pytest.fixture(scope="module")
def scenarios() -> "List[Scenario]":
    """从 AssetOpsBench 加载振动分析场景"""
    from evaluation.models import Scenario
    fpath = AOBENCH_SRC / "scenarios/local/vibration_utterance.json"
    if not fpath.exists():
        pytest.skip(f"AssetOpsBench scenarios not found: {fpath}")
    with open(fpath) as f:
        data = json.load(f)
    return [Scenario(**s) for s in data]


@pytest.fixture(scope="module")
def backend():
    """Agnes LLM backend"""
    api_key = os.getenv("AGNES_API_KEY", "")
    if not api_key:
        pytest.skip("AGNES_API_KEY not set")
    return GLMBackend(api_key=api_key, model="agnes-2.5-flash")


@pytest.fixture(scope="module")
def tool_registry():
    reg = get_tool_registry()
    return reg


# ════════════════════════════════════════════════════════════════
# Agent Runner
# ════════════════════════════════════════════════════════════════

AGENT_SYSTEM_PROMPT = """你是小雷 Agent，一个工业运维 AI 助手。
你的专长是振动分析、轴承故障诊断、预测性维护。
你可以使用以下工具：
- read_file: 读取文件
- execute_python: 执行 Python 代码进行计算
- web_search: 搜索网络信息
- fetch_url: 抓取网页
- git: Git 操作
请给出专业、准确的答案。对于计算类问题，使用 execute_python 进行精确计算。
"""


async def run_agent_question(backend, reg, question: str, timeout: int = 60) -> dict:
    """用小雷版 agent 回答一个问题"""
    start = time.time()

    tools = []
    for tool_def in reg._tools.values():
        tools.append({
            "type": "function",
            "function": {
                "name": tool_def.name,
                "description": tool_def.description,
                "parameters": tool_def.parameters,
            },
        })

    messages = [
        {"role": "system", "content": AGENT_SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]

    try:
        resp = await asyncio.wait_for(
            backend.chat_structured_stream(messages, tools=tools),
            timeout=timeout,
        )
        duration_ms = (time.time() - start) * 1000
        tool_calls = []
        if resp.tool_calls:
            for tc in resp.tool_calls:
                args = tc.get("function", {}).get("arguments", "{}")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        pass
                tool_calls.append({
                    "name": tc.get("function", {}).get("name", ""),
                    "arguments": args,
                })
        return {
            "answer": resp.content or "",
            "tool_calls": tool_calls,
            "duration_ms": duration_ms,
            "error": None,
        }
    except asyncio.TimeoutError:
        return {"answer": "", "tool_calls": [], "duration_ms": timeout * 1000, "error": "timeout"}
    except Exception as e:
        return {"answer": "", "tool_calls": [], "duration_ms": 0, "error": str(e)}


# ════════════════════════════════════════════════════════════════
# Tests
# ════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
@pytest.mark.real_llm
async def test_assetops_benchmark_runs(scenarios, backend, tool_registry, tmp_path):
    """跑全部 AssetOpsBench 振动场景并通过 llm_judge 评分"""
    test_scenarios = scenarios[:5]

    print(f"\n{'='*65}")
    print(f"  AssetOpsBench Benchmark — 小雷版 Agent")
    print(f"  场景数: {len(test_scenarios)} / {len(scenarios)}")
    print(f"  LLM: Agnes-2.5-flash")
    print(f"{'='*65}")

    trajectories = []
    for scenario in test_scenarios:
        print(f"\n[{scenario.id}] {scenario.category}: {scenario.text[:50]}...")
        result = await run_agent_question(backend, tool_registry, scenario.text)

        traj = PersistedTrajectory(
            run_id="xiaolei-test",
            scenario_id=scenario.id,
            runner="xiaolei-agent",
            model="agnes-2.5-flash",
            question=scenario.text,
            answer=result["answer"],
            trajectory=result,
        )
        trajectories.append(traj)

        status = "✓" if not result["error"] else "✗"
        print(f"  {status} len={len(result['answer'])}, tools={len(result['tool_calls'])}, ms={result['duration_ms']:.0f}")
        if result["error"]:
            print(f"      ERR: {result['error']}")

    # 保存 trajectories
    traj_dir = tmp_path / "trajectories"
    traj_dir.mkdir()
    for traj in trajectories:
        traj_file = traj_dir / f"{traj.scenario_id}.json"
        traj_file.write_text(json.dumps(traj.model_dump(), ensure_ascii=False, indent=2))

    # 用 AssetOpsBench 评分
    print(f"\n{'='*65}")
    print(f"  Scoring with llm_judge...")
    print(f"{'='*65}")

    from evaluation.scorers.llm_judge import LLMJudgeScorer
    judge = LLMJudgeScorer(backend)

    results = []
    for scenario, traj in zip(test_scenarios, trajectories):
        score = judge(scenario, traj.answer, json.dumps(traj.trajectory or {}))
        results.append(score)
        status = "✓" if score.passed else "✗"
        print(f"  [{scenario.id}] {status} score={score.score:.3f} passed={score.passed}")

    passed = sum(1 for s in results if s.passed)
    avg_score = sum(s.score for s in results) / len(results) if results else 0
    print(f"\n{'='*65}")
    print(f"  Result: {passed}/{len(results)} passed, avg_score={avg_score:.3f}")
    print(f"{'='*65}\n")


@pytest.mark.asyncio
@pytest.mark.real_llm
async def test_assetops_benchmark_quick_scoring(scenarios, backend, tool_registry):
    """快速测试：只跑 2 个场景验证流程"""
    test_scenarios = scenarios[:2]

    print(f"\n  Quick benchmark: {len(test_scenarios)} scenarios")

    trajectories = []
    for scenario in test_scenarios:
        result = await run_agent_question(backend, tool_registry, scenario.text)
        traj = PersistedTrajectory(
            run_id="xiaolei-quick",
            scenario_id=scenario.id,
            runner="xiaolei-agent",
            model="agnes-2.5-flash",
            question=scenario.text,
            answer=result["answer"],
            trajectory=result,
        )
        trajectories.append(traj)
        print(f"  [{scenario.id}] answer_len={len(result['answer'])}")

    from evaluation.scorers.llm_judge import LLMJudgeScorer
    judge = LLMJudgeScorer(backend)

    for scenario, traj in zip(test_scenarios, trajectories):
        score = judge(scenario, traj.answer, json.dumps(traj.trajectory or {}))
        print(f"  [{scenario.id}] score={score.score:.3f} passed={score.passed}")


def test_assetops_scenarios_loaded():
    """验证场景数据可加载"""
    fpath = AOBENCH_SRC / "scenarios/local/vibration_utterance.json"
    if not fpath.exists():
        pytest.skip(f"Scenario file not found: {fpath}")
    with open(fpath) as f:
        data = json.load(f)
    assert len(data) > 0, "No scenarios loaded"
    for s in data:
        assert "id" in s
        assert "text" in s
        assert "category" in s


def test_assetops_scorer_registered():
    """验证 AssetOpsBench scorer 可注册"""
    from evaluation.scorers import names
    assert "static_json" in names()


def test_assetops_benchmark_scenario_count():
    """验证场景数量符合预期"""
    fpath = AOBENCH_SRC / "scenarios/local/vibration_utterance.json"
    if not fpath.exists():
        pytest.skip(f"Scenario file not found: {fpath}")
    with open(fpath) as f:
        data = json.load(f)
    assert len(data) == 24, f"Expected 24 scenarios, got {len(data)}"
