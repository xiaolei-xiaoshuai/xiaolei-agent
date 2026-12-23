"""回归守卫 (2026-11-14): write_todos 与计划步骤的鲁棒匹配 + 新建步骤。

根因: 旧实现只用 `content[:12] in d or d[:12] in content` 做前缀匹配:
  1) 措辞稍有差异(如"写配置" vs "修改 config.yaml 配置")就匹配不上;
  2) 只处理 completed→done 和 in_progress→running 两种状态转移;
  3) 无法匹配到现有步骤的 todo 会被静默忽略, 模型无法通过 write_todos 扩展计划。

修法: 新增 _normalize_match_text / _match_todo_to_step (精确→包含→词汇重叠),
      增加 pending 回退和 failed 处理, 未匹配的 todo 自动新建计划步骤。

守卫:
  - 精确/包含/词汇重叠匹配都能命中对应步骤并同步状态
  - 未匹配的 todo 新建 PlanStep 并追加到 ctx.plan
  - pending/failed 状态也能正确同步
  - 返回信息包含匹配数/新增数
  - 无 ctx 时退化为纯确认, 不崩溃
"""

import pytest

from types import SimpleNamespace

import core.multi_agent_v2.tools.tool_registry as tr


class _FakeStep:
    def __init__(self, index, description, status="pending"):
        self.index = index
        self.description = description
        self.status = status


def _ctx(steps):
    return SimpleNamespace(plan=steps, _agent_claims_complete=False)


@pytest.mark.asyncio
async def test_exact_match_syncs_status_to_done():
    """归一化后的精确匹配应把步骤标记 done。"""
    steps = [_FakeStep(1, "读取配置文件 config.yaml")]
    ctx = _ctx(steps)
    await tr._handle_write_todos(
        {"todos": [{"content": "读取配置文件 config.yaml", "status": "completed"}]},
        ctx,
    )
    assert steps[0].status == "done", f"精确匹配应标 done: {steps[0].status}"


@pytest.mark.asyncio
async def test_containment_match_todo_in_description():
    """Todo 是描述的前缀(旧前缀匹配场景)应命中。"""
    steps = [_FakeStep(1, "读取配置文件 config.yaml")]
    ctx = _ctx(steps)
    await tr._handle_write_todos(
        {"todos": [{"content": "读取配置文件", "status": "completed"}]},
        ctx,
    )
    assert steps[0].status == "done", f"包含匹配应标 done: {steps[0].status}"


@pytest.mark.asyncio
async def test_containment_match_description_in_todo():
    """描述是 todo 的前缀(更详细的 todo)应命中。"""
    steps = [_FakeStep(1, "修改 app_config.json 配置")]
    ctx = SimpleNamespace(
        plan=steps,
        _agent_claims_complete=False,
        tool_results=[
            {
                "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/app_config.json"}},
                "success": True,
                "result": {"content": [{"text": "ok"}]},
            }
        ],
    )
    await tr._handle_write_todos(
        {"todos": [{"content": "修改 app_config.json 配置并重启服务", "status": "completed"}]},
        ctx,
    )
    assert steps[0].status == "done", f"反向包含匹配应标 done: {steps[0].status}"


@pytest.mark.asyncio
async def test_overlap_match_different_wording():
    """措辞差异但共享核心词(如"写配置" vs "修改 config.yaml 配置")应命中。"""
    steps = [_FakeStep(1, "读取配置文件 config.yaml")]
    ctx = _ctx(steps)
    await tr._handle_write_todos(
        {"todos": [{"content": "写配置", "status": "in_progress"}]},
        ctx,
    )
    assert steps[0].status == "running", f"词汇重叠匹配应标 running: {steps[0].status}"


@pytest.mark.asyncio
async def test_unmatched_todo_creates_new_step():
    """无法匹配到现有步骤的 todo 应新建 PlanStep 并追加。"""
    steps = [_FakeStep(1, "读取配置文件")]
    ctx = _ctx(steps)
    result = await tr._handle_write_todos(
        {"todos": [{"content": "部署到生产环境", "status": "pending"}]},
        ctx,
    )
    assert len(ctx.plan) == 2, f"应新建一个步骤: {len(ctx.plan)}"
    assert ctx.plan[1].description == "部署到生产环境"
    assert ctx.plan[1].status == "pending"
    assert ctx.plan[1].index == 2
    # 2026-11-15 迁移: 新增/匹配 计数从 data 移到 _extra_contexts (控制面噪声,
    # 不再糊进时间线清单行). 断言语义不变 — 计数仍在返回值里, 只是字段换了。
    extra = "；".join(result.get("_extra_contexts") or [])
    assert "新增 1 步骤" in extra, f"extra 应提及新增: {extra}"
    assert "新增 1 步骤" not in result["data"], f"data 不该有新增附注: {result['data']}"


@pytest.mark.asyncio
async def test_pending_status_reverts_done_to_pending():
    """(迁移 2026-12-05 §4.5 规则1: 进度只前进不倒退)

    旧语义"todo pending 把 done 步骤打回 pending"是「清单换三次、进度标不准」
    的直接机制, 已删。现口径: pending 不得回退已 done/running 步骤 —
    真要重开须走显式计划修订 (P2), 非 write_todos 静默回退。
    函数名保留以锚定旧守卫位置, 断言已翻转为前进不倒退。
    """
    steps = [_FakeStep(1, "读取配置文件", status="done")]
    ctx = _ctx(steps)
    await tr._handle_write_todos(
        {"todos": [{"content": "读取配置文件", "status": "pending"}]},
        ctx,
    )
    assert steps[0].status == "done", f"pending 不得回退 done: {steps[0].status}"


@pytest.mark.asyncio
async def test_failed_status_sets_step_failed():
    """Todo 状态为 failed 时, 对应步骤应标记 failed。"""
    steps = [_FakeStep(1, "运行测试", status="running")]
    ctx = _ctx(steps)
    await tr._handle_write_todos(
        {"todos": [{"content": "运行测试", "status": "failed"}]},
        ctx,
    )
    assert steps[0].status == "failed", f"failed 应标记: {steps[0].status}"


@pytest.mark.asyncio
async def test_return_message_includes_match_and_create_counts():
    """返回文本应包含匹配数和新增数。"""
    steps = [_FakeStep(1, "读取配置文件")]
    ctx = _ctx(steps)
    result = await tr._handle_write_todos(
        {
            "todos": [
                {"content": "读取配置文件", "status": "completed"},  # 匹配
                {"content": "新增任务", "status": "pending"},        # 新建
            ]
        },
        ctx,
    )
    # 2026-11-15 迁移: 匹配/新增 计数走 _extra_contexts (LLM 可见), 不进 data
    extra = "；".join(result.get("_extra_contexts") or [])
    assert "匹配 1 步骤" in extra, f"extra 应提及匹配数: {extra}"
    assert "新增 1 步骤" in extra, f"extra 应提及新增数: {extra}"
    assert "匹配" not in result["data"], f"data 不该有匹配附注: {result['data']}"


@pytest.mark.asyncio
async def test_no_ctx_pure_confirmation():
    """无 ctx 时退化为纯确认, 不崩溃。"""
    result = await tr._handle_write_todos(
        {"todos": [{"content": "测试", "status": "completed"}]},
        None,
    )
    assert "任务清单已更新" in result["data"]


@pytest.mark.asyncio
async def test_empty_todos_early_return():
    """空 todos 直接返回。"""
    result = await tr._handle_write_todos({"todos": []}, None)
    assert "todos 为空" in result["data"]


@pytest.mark.asyncio
async def test_in_progress_sets_running_from_pending():
    """in_progress 状态应把 pending 步骤标为 running。"""
    steps = [_FakeStep(1, "执行部署", status="pending")]
    ctx = _ctx(steps)
    await tr._handle_write_todos(
        {"todos": [{"content": "执行部署", "status": "in_progress"}]},
        ctx,
    )
    assert steps[0].status == "running", f"in_progress 应标 running: {steps[0].status}"
