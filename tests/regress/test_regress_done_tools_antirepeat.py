# tests/regress/test_regress_done_tools_antirepeat.py
"""回归守卫 (2026-10-20): 治"忘了就重跑同一工具" — 事实摘要 + 大输出存档 + 执行前回放。

根因 (oil-pipe 复盘, 25 次 execute_shell 触顶):
  execute_shell 输出 >5000 字符被截断, LLM 看到"没拿到全文" → 换写法重跑 → 又被截断;
  旧 `_truncate` 把全文写到 `~/.xiaolei/truncated/<tool>_<pid>.txt` 却只提示"完整内容存于
  工作目录":
    1) 路径没给 → LLM 根本读不到全文;
    2) 按 pid 命名 → 下一次调用直接覆盖上一次存档 (等于没存档);
    3) 上下文压缩 (L1a 清中段 tool 结果 / 滑动窗口摘要) 会把旧工具结果整段抹掉 →
       LLM 连"我查过什么"都看不见, 只能重跑重建认知。
  另外 `_shell_fact_track` 是"先执行后判定", 拦不住"换写法"的变体, 每次仍付全量扫描成本。

三道防线 (本文件逐一上锁):
  A. `_truncate` → 内容寻址存档 + 提示带 `<绝对路径>` + "用 read_file 读, 别重跑命令";
  B. 同一**只读**命令的大输出已存档 → 第二次执行前直接回放存档 (不再真跑);
     任何写操作 (write_file/edit_file/非只读 shell) 让本会话存档失效;
  C. 每轮 system 注入 `<done_tools>` 事实摘要 (工具/参数/成败/体量/全文路径), 与压缩解耦。
"""

import inspect
import os
import re
from types import SimpleNamespace

import pytest

import core.multi_agent_v2.agents.react_core as rc
import core.multi_agent_v2.tools.tool_registry as tr
from core.multi_agent_v2.tools.tool_result import bound_result

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SPILL_RE = re.compile(r"完整输出已存档:\s*<([^>]+)>")
_BIG = "Z" * 9000          # > execute_shell 的 5000 上限
_CMD = "find /tmp -type f"


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    """每测试隔离: 存档落临时 state 目录 + 清空模块级事实账/回放缓存。"""
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "state"))
    tr._handle_execute_shell._cmd_count = {}
    tr._SHELL_REPLAY.clear()
    yield
    tr._SHELL_REPLAY.clear()
    tr._handle_execute_shell._cmd_count = {}


def _install_body(monkeypatch, payload, calls):
    """替换 shell 执行体, 记录真实执行次数 (hermetic: 不起子进程)。"""
    async def _fake(command, args):
        calls.append(command)
        return {"result": {"content": [{"text": payload}]}}
    monkeypatch.setattr(tr, "_execute_shell_body", _fake)


# ── A. 截断存档: 路径可读 + 内容完整 + 内容寻址幂等 ────────────────────────────
def test_truncation_spills_full_text_with_readable_path():
    out = bound_result("execute_shell", _BIG)
    assert len(out) < len(_BIG), "超限必须截断"
    m = _SPILL_RE.search(out)
    assert m, f"截断提示必须带存档路径 (旧实现没给路径): {out[:200]}"
    path = m.group(1)
    assert os.path.isabs(path), f"必须是绝对路径: {path}"
    with open(path, encoding="utf-8") as f:
        assert f.read() == _BIG, "存档必须是完整原文, 不是截断后的文本"
    assert "read_file" in out and "不要换写法重跑" in out, (
        "提示必须给出正确出路: 读存档文件, 而不是重跑命令")


def test_spill_is_content_addressed_and_idempotent():
    p1 = _SPILL_RE.search(bound_result("grep", "y" * 9000)).group(1)
    p2 = _SPILL_RE.search(bound_result("grep", "y" * 9000)).group(1)
    assert p1 == p2, "同一内容必须落到同一路径 (旧实现按 pid 命名会互相覆盖)"
    assert os.path.exists(p1)


# ── B. 执行前回放: 同一只读命令的大输出不再重复执行 ───────────────────────────
@pytest.mark.asyncio
async def test_second_identical_readonly_command_replays_instead_of_executing(monkeypatch):
    calls = []
    _install_body(monkeypatch, _BIG, calls)

    await tr._handle_execute_shell({"command": _CMD, "_session_id": "s1"})
    assert calls == [_CMD], "首次必须真执行"

    r2 = await tr._handle_execute_shell({"command": _CMD, "_session_id": "s1"})
    assert len(calls) == 1, f"第二次同一只读命令不应再真执行, 实际 {calls}"
    text = r2["result"]["content"][0]["text"]
    assert "不再重复执行" in text
    assert _SPILL_RE.search(text), f"回放必须给出存档路径: {text[:200]}"
    assert "read_file" in text


@pytest.mark.asyncio
async def test_small_output_is_never_replayed(monkeypatch):
    """小输出模型本来就拿全了 → 不改变原有语义 (零回归)。"""
    calls = []
    _install_body(monkeypatch, "tiny-output", calls)
    await tr._handle_execute_shell({"command": "ls /tmp", "_session_id": "s2"})
    await tr._handle_execute_shell({"command": "ls /tmp", "_session_id": "s2"})
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_write_tool_invalidates_replays(monkeypatch):
    calls = []
    _install_body(monkeypatch, _BIG, calls)
    await tr._handle_execute_shell({"command": _CMD, "_session_id": "s3"})

    tr.invalidate_shell_replays("s3")          # 相当于 write_file 成功
    await tr._handle_execute_shell({"command": _CMD, "_session_id": "s3"})
    assert len(calls) == 2, "写操作后必须重新真执行 (文件变了, 旧存档不再是最新事实)"


@pytest.mark.asyncio
async def test_mutating_shell_invalidates_session_replays(monkeypatch):
    calls = []
    _install_body(monkeypatch, _BIG, calls)
    await tr._handle_execute_shell({"command": _CMD, "_session_id": "s4"})
    await tr._handle_execute_shell({"command": "mkdir /tmp/zzz_probe", "_session_id": "s4"})
    await tr._handle_execute_shell({"command": _CMD, "_session_id": "s4"})
    assert len(calls) == 3, "非只读命令必须让本会话回放存档失效"


@pytest.mark.asyncio
async def test_replays_are_session_scoped(monkeypatch):
    calls = []
    _install_body(monkeypatch, _BIG, calls)
    await tr._handle_execute_shell({"command": _CMD, "_session_id": "s5a"})
    await tr._handle_execute_shell({"command": _CMD, "_session_id": "s5b"})
    assert len(calls) == 2, "异会话不得共享回放存档"


@pytest.mark.asyncio
async def test_repeated_replays_are_hard_rejected(monkeypatch):
    """回放不能变成新的死循环: 连续要同一份存档 ≥3 次 → 走原硬拒, 不再给内容。"""
    calls = []
    _install_body(monkeypatch, _BIG, calls)
    await tr._handle_execute_shell({"command": _CMD, "_session_id": "s6"})
    results = []
    for _ in range(4):
        results.append(await tr._handle_execute_shell(
            {"command": _CMD, "_session_id": "s6"}))
    assert len(calls) == 1, "全程只真执行一次"
    assert results[-1].get("success") is False, (
        f"连续回放同样内容必须硬拒, 否则回放绕过事实账成了新死循环: {results[-1]}")
    assert "探查被拒" in results[-1]["result"]["content"][0]["text"]


@pytest.mark.parametrize("cmd,expected", [
    ("ls /tmp", True),
    ("find . -type f", True),
    ("git status", True),
    ("git ls-files", True),
    ("ls /tmp | grep x", False),          # 管道: 保守拒绝
    ("ls /tmp > out.txt", False),         # 重定向: 可能写文件
    ("rm -rf /tmp/x", False),
    ("mkdir /tmp/x", False),
    ("git commit -m x", False),
    ("find . -name '*.py' -exec rm {} ;", False),
    ("", False),
])
def test_read_only_classifier_is_conservative(cmd, expected):
    assert tr._is_read_only_shell(cmd) is expected


# ── C. <done_tools> 事实摘要 ───────────────────────────────────────────────────
def test_done_tools_records_facts_with_spill_and_dedupes():
    ctx = SimpleNamespace(_done_tools=[])
    spill = "/tmp/state/truncated/execute_shell_deadbeef.txt"
    rc._record_done_tool(
        ctx, "execute_shell", {"command": _CMD}, True,
        f"head\n完整输出已存档: <{spill}>；需要细节请用 read_file")
    rc._record_done_tool(ctx, "execute_shell", {"command": _CMD}, True, "second-run")
    rc._record_done_tool(ctx, "read_file", {"path": "core/a.py"}, True, "content")

    assert len(ctx._done_tools) == 2, f"同 (tool,arg) 必须合并: {ctx._done_tools}"
    block = rc._render_done_tools(ctx)
    assert "<done_tools" in block and "</done_tools>" in block
    assert "×2" in block, f"重复次数必须体现: {block}"
    assert spill in block, f"全文路径必须进事实块: {block}"
    assert "read_file" in block and "core/a.py" in block
    assert "禁止换写法重跑" in block, "块内必须带硬约束 (note)"


def test_done_tools_render_is_bounded_and_keeps_newest():
    ctx = SimpleNamespace(_done_tools=[])
    for i in range(15):
        rc._record_done_tool(ctx, "read_file", {"path": f"f{i}.py"}, True, "x")
    block = rc._render_done_tools(ctx)
    lines = [ln for ln in block.splitlines() if ln.startswith("- ")]
    assert len(lines) <= rc._DONE_TOOLS_RENDER, f"渲染行数必须封顶: {len(lines)}"
    assert "f14.py" in block, "必须保留最新事实"
    assert "f0.py" not in block, "最旧的应被丢弃"
    assert len(block) <= rc._DONE_TOOLS_CHAR_CAP + 200


def test_done_tools_empty_returns_empty_block():
    assert rc._render_done_tools(SimpleNamespace(_done_tools=[])) == ""
    assert rc._render_done_tools(SimpleNamespace()) == ""


def test_done_tools_skips_noise_tools_and_bad_args():
    ctx = SimpleNamespace(_done_tools=[])
    rc._record_done_tool(ctx, "update_goal", {"progress": 50}, True, "ok")
    rc._record_done_tool(ctx, "todo", {"items": []}, True, "ok")
    rc._record_done_tool(ctx, "read_file", None, True, "ok")   # 非 dict 参数
    assert len(ctx._done_tools) == 1, f"噪音工具必须跳过: {ctx._done_tools}"
    assert ctx._done_tools[0]["tool"] == "read_file"


# ── 接线守卫: 光有函数不算, 必须在真实调用路径上被调用 ────────────────────────
def test_done_tools_is_wired_into_system_prompt_and_tool_loop():
    """光有函数不算 — 必须在真实调用路径上被调用 (上一轮 P1 就栽在"类在但没接线")。"""
    prompt_src = inspect.getsource(rc.ReActCoreMiddleware.on_llm_invoke)
    assert "_render_done_tools(ctx)" in prompt_src, "摘要必须真的拼进 system prompt"

    tool_src = inspect.getsource(rc.ReActCoreMiddleware.on_tool_invoke)
    assert "_record_done_tool(ctx" in tool_src, "工具结果必须真的记入事实账"
    assert "invalidate_shell_replays" in tool_src, "写操作必须让 shell 回放失效"

    # 回放缓存不能跨"任务回合"存活 (用户说"再看看"必须真跑)
    run_src = inspect.getsource(rc.run_react)
    assert "invalidate_shell_replays" in run_src, "新任务回合入口必须清回放桶"


def test_prompt_has_antirepeat_rule():
    """<done_tools> 事实块由 _render_done_tools 运行时注入 system prompt（与 base.txt 解耦）。

    迁移说明 (2026-10-25 合 main)：旧版直接断言 base.txt 含 <done_tools> 字面量，
    但 prompt 重构（验收纪律段）后 base.txt 不再写死 <done_tools>，机制本身仍在
    （react_core._render_done_tools + run_react 注入点）。故改为锁**运行时注入链路**：
    ① _render_done_tools 有记录时确实产出 <done_tools> 块；
    ② run_react 里有 `_render_done_tools(ctx)` 调用点；
    ③ _record_done_tool 把工具/参数/成败/存档路径压成一行事实。
    防的是「done_tools 注入被拆掉」，不是某个 prompt 字面量。
    """
    import inspect
    import core.multi_agent_v2.agents.react_core as rc
    from types import SimpleNamespace

    # ① _render_done_tools 有记录 → 产出含 <done_tools> 的块
    ctx = SimpleNamespace(_done_tools=[])
    rc._record_done_tool(ctx, "execute_shell", {"command": "ls"}, True, "ok")
    block = rc._render_done_tools(ctx)
    assert "<done_tools" in block and "</done_tools>" in block  # 开标签可带 note 属性
    assert "execute_shell" in block

    # 空会话不注入（零回归：不改空 prompt）
    assert rc._render_done_tools(SimpleNamespace()) == ""

    # ② 注入调用点在模块级（_build_system_prompt / run_react 内某函数），用模块源码查
    import inspect as _insp
    mod_src = _insp.getsource(rc)
    assert "_render_done_tools(ctx)" in mod_src, "react_core 已不注入 <done_tools> 事实块"

    # ③ _record_done_tool 落一行事实（含工具名 + 成败 + 存档路径语义）
    ctx2 = SimpleNamespace(_done_tools=[])
    rc._record_done_tool(ctx2, "execute_shell", {"command": "ls"}, False, "boom")
    assert ctx2._done_tools and len(ctx2._done_tools) == 1
