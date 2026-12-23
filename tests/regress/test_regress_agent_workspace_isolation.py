"""守卫: Agent 独立工作区（~/.xiaolei/workspaces/<session>_<label_hash>/）与写入路径映射。

2026-11-20 用户拍板第 2/3 条洞察:
  ② 写入位置不该基于项目目录 → 该落 ~/.xiaolei/ 下的专门区域；
  ③ 每个编排 Agent 必须有**自己**的工作区（否则 3 个节点互相覆盖 v2_result.txt）。

设计红线（本文件逐条钉死，改动前先看 core/xiaolei/workspace.py 的模块注释）:
  · **未绑定 = 零行为**: 没调 bind_agent_workspace 时 write_file/read_file 行为
    逐字节不变（resolve_in_workspace 恒等）—— 这是编排接线点通电前不回归的保证。
  · 写入侧强映射, 读取侧保守回退: 读取只在「工作区里真有该文件」时改道，否则
    被绑定的 agent 读 `core/paths.py` 会静默读错/读空（仓库读取必须零影响）。
  · 路径安全: `..` 穿越 / 绝对路径 / `~/Desktop` 一律不映射。

测试隔离: 全部走 set_workspaces_root(tmp_path), 绝不写真生产目录 ~/.xiaolei/。
"""

import os

import pytest


# ══════════════════════════════════════════════════════════════════════
# fixtures
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def ws_root(tmp_path, monkeypatch):
    """把工作区 root 指到 tmp_path，并清掉可能残留的绑定。"""
    from core.xiaolei import workspace as ws

    root = tmp_path / "workspaces"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XIAOLEI_WORKSPACES_ROOT", str(root))
    ws.set_workspaces_root(str(root))
    # 清掉单例（root 换了新的，旧单例可能已固化路径）
    ws._default_manager = None
    yield root
    ws.set_workspaces_root("")
    ws._default_manager = None


# ══════════════════════════════════════════════════════════════════════
# 1. WorkspaceManager 单元
# ══════════════════════════════════════════════════════════════════════

def test_workspace_manager_creates_layout_and_metadata(ws_root):
    """ensure() 建齐四个子目录 + metadata.json，且幂等。"""
    from core.xiaolei.workspace import WorkspaceManager

    mgr = WorkspaceManager()
    p = mgr.ensure("s1_abcd1234", session_id="s1", label="engine")

    assert os.path.isdir(p)
    for sub in ("inputs", "outputs", "temp", "logs"):
        assert os.path.isdir(os.path.join(p, sub)), f"缺子目录 {sub}"
    assert os.path.isfile(os.path.join(p, "metadata.json"))

    # 幂等: 再 ensure 一次 metadata 的 created_at 不变
    import json
    first = json.loads(open(os.path.join(p, "metadata.json"), encoding="utf-8").read())
    mgr.ensure("s1_abcd1234", session_id="s1", label="engine")
    again = json.loads(open(os.path.join(p, "metadata.json"), encoding="utf-8").read())
    assert first["created_at"] == again["created_at"], "metadata 被覆盖，created_at 丢了"


def test_workspace_write_read_and_state(ws_root):
    """write_output 落 outputs/，记进 state.json，read_output 能读回。"""
    from core.xiaolei.workspace import WorkspaceManager

    mgr = WorkspaceManager()
    mgr.ensure("k1", session_id="s", label="l")
    target = mgr.write_output("k1", "report.md", "# hi")

    assert target.endswith(os.path.join("outputs", "report.md"))
    assert mgr.read_output("k1", "report.md") == "# hi"
    assert any(f.endswith("report.md") for f in mgr.files_written("k1"))


def test_workspace_write_output_rejects_traversal(ws_root):
    """路径穿越: `../../evil.md` 必须被打回成 outputs 下的安全名，绝不跳出工作区。"""
    from core.xiaolei.workspace import WorkspaceManager

    mgr = WorkspaceManager()
    ws = mgr.ensure("k2", session_id="s", label="l")
    target = mgr.write_output("k2", "../../evil.md", "x")

    assert os.path.realpath(target).startswith(os.path.realpath(ws)), \
        f"写穿出工作区: {target}"
    assert ".." not in os.path.relpath(target, ws)


def test_workspace_cleanup_and_list(ws_root):
    """cleanup 删除；list_workspaces 能枚举。"""
    from core.xiaolei.workspace import WorkspaceManager

    mgr = WorkspaceManager()
    mgr.ensure("ka", session_id="s", label="a")
    mgr.ensure("kb", session_id="s", label="b")

    keys = [w["key"] for w in mgr.list_workspaces()]
    assert "ka" in keys and "kb" in keys

    assert mgr.cleanup("ka") is True
    assert "ka" not in [w["key"] for w in mgr.list_workspaces()]
    assert mgr.cleanup("ka") is False  # 已删 → False


def test_workspace_key_unique_per_label(ws_root):
    """不同 label → 不同 key（这是「每个 Agent 独立工作区」的根）。"""
    from core.xiaolei.workspace import workspace_key_for

    a = workspace_key_for("sess", "engine")
    b = workspace_key_for("sess", "ui")
    assert a != b
    # 同 session + 同 label → 稳定（幂等复用，不每次新建目录）
    assert workspace_key_for("sess", "engine") == a


# ══════════════════════════════════════════════════════════════════════
# 2. resolve_in_workspace 纯函数（写入侧）
# ══════════════════════════════════════════════════════════════════════

def test_unbound_is_identity(ws_root):
    """未绑定 → 恒等。编排接线点通电前必须零行为（本条是本设计的生命线）。"""
    from core.xiaolei.workspace import resolve_in_workspace

    for raw in ("out.txt", "src/engine.js", "~/Desktop/a.md", "/tmp/x.txt"):
        assert resolve_in_workspace(raw) == raw, f"未绑定却改了 {raw}"


def test_bound_relative_maps_to_outputs(ws_root):
    """绑定后相对路径 → <ws>/outputs/<path>，目录结构保留。"""
    from core.xiaolei.workspace import bind_agent_workspace, resolve_in_workspace

    with bind_agent_workspace("sess", "engine") as wsp:
        got = resolve_in_workspace("src/engine.js")
        assert got == os.path.join(wsp, "outputs", "src", "engine.js")
        assert resolve_in_workspace("out.txt") == os.path.join(wsp, "outputs", "out.txt")


def test_bound_absolute_and_desktop_untouched(ws_root):
    """绝对路径 / ~/ 桌面写法不被抢 —— 用户显式指定位置必须尊重。"""
    from core.xiaolei.workspace import bind_agent_workspace, resolve_in_workspace

    with bind_agent_workspace("sess", "engine"):
        assert resolve_in_workspace("/tmp/x.txt") == "/tmp/x.txt"
        assert resolve_in_workspace("~/Desktop/a.md") == "~/Desktop/a.md"
        assert resolve_in_workspace("/Users/u/Desktop/a.md") == "/Users/u/Desktop/a.md"
        assert resolve_in_workspace("桌面/a.md") == "桌面/a.md"


def test_bound_traversal_not_mapped(ws_root):
    """含 `..` → 交回原路径（让既有守卫报错），绝不映射。"""
    from core.xiaolei.workspace import bind_agent_workspace, resolve_in_workspace

    with bind_agent_workspace("sess", "engine"):
        assert resolve_in_workspace("../../etc/passwd") == "../../etc/passwd"


def test_nested_binding_restores_outer(ws_root):
    """嵌套绑定: 最内层生效，退出恢复外层（token 精确配对）。"""
    from core.xiaolei.workspace import bind_agent_workspace, current_workspace

    with bind_agent_workspace("s", "outer") as outer:
        with bind_agent_workspace("s", "inner") as inner:
            assert current_workspace() == inner
            assert inner != outer
        assert current_workspace() == outer


# ══════════════════════════════════════════════════════════════════════
# 3. resolve_existing_in_workspace（读取侧保守语义）
# ══════════════════════════════════════════════════════════════════════

def test_read_falls_back_when_not_in_workspace(ws_root):
    """工作区里没有 → 回退原路径（仓库读取零影响，这是防静默读错的关键）。"""
    from core.xiaolei.workspace import (
        bind_agent_workspace,
        resolve_existing_in_workspace,
    )

    with bind_agent_workspace("sess", "engine"):
        # 工作区 outputs 下没有 core/paths.py
        assert resolve_existing_in_workspace("core/paths.py") == "core/paths.py"


def test_read_redirects_when_present_in_workspace(ws_root):
    """工作区里真有（自己刚写的）→ 改道读工作区，上下游一致。"""
    from core.xiaolei.workspace import (
        bind_agent_workspace,
        resolve_existing_in_workspace,
    )

    with bind_agent_workspace("sess", "engine") as wsp:
        os.makedirs(os.path.join(wsp, "outputs"), exist_ok=True)
        with open(os.path.join(wsp, "outputs", "notes.md"), "w", encoding="utf-8") as f:
            f.write("mine")
        got = resolve_existing_in_workspace("notes.md")
        assert got == os.path.join(wsp, "outputs", "notes.md")


# ══════════════════════════════════════════════════════════════════════
# 4. write_file / read_file 端到端
# ══════════════════════════════════════════════════════════════════════

def _ok(res) -> bool:
    """tool_result 的成功位。工具层有两种口径（ok / success），都认。"""
    return bool(res.get("ok", res.get("success")))


def _text(res) -> str:
    """工具返回里的正文（data / output / error 都收进来，便于失败时看清原因）。"""
    return " ".join(str(res.get(k) or "") for k in ("data", "output", "error"))


@pytest.mark.asyncio
async def test_write_file_relative_lands_in_bound_workspace(ws_root):
    """端到端: 绑定后 write_file 的相对路径落进该 agent 的 outputs/。"""
    from core.multi_agent_v2.tools import tool_registry as tr
    from core.xiaolei.workspace import bind_agent_workspace

    with bind_agent_workspace("sess", "engine") as wsp:
        res = await tr._handle_write_file(
            {"path": "engine_out.txt", "content": "ENGINE-CONTENT-1"}
        )
    assert _ok(res), f"write_file 失败: {res}"
    target = os.path.join(wsp, "outputs", "engine_out.txt")
    assert os.path.isfile(target), f"没落到工作区: {target}（实际: {_text(res)}）"
    assert "ENGINE-CONTENT-1" in open(target, encoding="utf-8").read()


@pytest.mark.asyncio
async def test_write_file_unbound_keeps_old_behavior(ws_root, tmp_path, monkeypatch):
    """未绑定 → 相对路径照旧落 cwd（零回归对照）。"""
    from core.multi_agent_v2.tools import tool_registry as tr

    cwd = tmp_path / "proj"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    res = await tr._handle_write_file({"path": "plain.txt", "content": "PLAIN-1"})
    assert _ok(res), f"write_file 失败: {res}"
    assert (cwd / "plain.txt").is_file(), f"未绑定时应写进 cwd（实际: {_text(res)}）"


@pytest.mark.asyncio
async def test_two_agents_do_not_overwrite_each_other(ws_root):
    """用户核心诉求: 两个 agent 写同名文件，各自独立，互不覆盖。"""
    from core.multi_agent_v2.tools import tool_registry as tr
    from core.xiaolei.workspace import bind_agent_workspace

    with bind_agent_workspace("sess", "engine") as w1:
        r1 = await tr._handle_write_file({"path": "result.txt", "content": "BY-ENGINE"})
    with bind_agent_workspace("sess", "ui") as w2:
        r2 = await tr._handle_write_file({"path": "result.txt", "content": "BY-UI"})
    assert _ok(r1) and _ok(r2), f"写入失败: {r1} / {r2}"

    assert w1 != w2, "两个 agent 共用了同一个工作区"
    a = open(os.path.join(w1, "outputs", "result.txt"), encoding="utf-8").read()
    b = open(os.path.join(w2, "outputs", "result.txt"), encoding="utf-8").read()
    assert a == "BY-ENGINE", f"engine 的成果被覆盖: {a!r}"
    assert b == "BY-UI", f"ui 的成果被覆盖: {b!r}"


@pytest.mark.asyncio
async def test_read_file_reads_back_own_output(ws_root):
    """端到端上下游一致: 写进工作区后 read_file 相对路径能读回。"""
    from core.multi_agent_v2.tools import tool_registry as tr
    from core.xiaolei.workspace import bind_agent_workspace

    with bind_agent_workspace("sess", "notes") as wsp:
        wres = await tr._handle_write_file({"path": "n.md", "content": "NOTES-BODY"})
        res = await tr._handle_read_file({"path": "n.md"})
    assert _ok(wres), f"写入失败: {wres}"
    assert _ok(res), f"read_file 失败: {res}"
    assert "NOTES-BODY" in _text(res), f"没读回自己写的: {_text(res)[:200]}"


@pytest.mark.asyncio
async def test_write_file_absolute_path_not_hijacked(ws_root, tmp_path):
    """端到端: 绝对路径不被工作区抢走。"""
    from core.multi_agent_v2.tools import tool_registry as tr
    from core.xiaolei.workspace import bind_agent_workspace

    target = tmp_path / "abs_out.txt"
    with bind_agent_workspace("sess", "engine"):
        res = await tr._handle_write_file(
            {"path": str(target), "content": "ABS-1"}
        )
    assert _ok(res), f"write_file 失败: {res}"
    assert target.is_file(), f"绝对路径应写到你指定的位置（实际: {_text(res)}）"


@pytest.mark.asyncio
async def test_workspace_module_failure_never_blocks_write(ws_root, tmp_path, monkeypatch):
    """兜底: 工作区模块抛异常时 write_file 照旧成功（能力件绝不阻断主流程）。"""
    from core.multi_agent_v2.tools import tool_registry as tr
    from core.xiaolei import workspace as ws

    monkeypatch.setattr(ws, "resolve_in_workspace",
                        lambda p, manager=None: (_ for _ in ()).throw(RuntimeError("boom")))
    cwd = tmp_path / "p2"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    res = await tr._handle_write_file({"path": "safe.txt", "content": "SAFE-1"})
    assert _ok(res), f"工作区异常不该阻断写入: {res}"
    assert (cwd / "safe.txt").is_file()


# ══════════════════════════════════════════════════════════════════════
# 5. 激活前置条件（通电前必须先补契约，否则节点会被判「缺少必需文件」）
# ══════════════════════════════════════════════════════════════════════

def test_contract_accepts_bare_name_written_in_workspace(ws_root):
    """裸文件名: 契约按 basename 认「写哪儿都算交付」→ 落工作区也能满足。

    这条是「工作区改道可以通电」的正面依据。
    """
    from core.multi_agent_v2.agents.completion_contract import _required_file_present
    from core.xiaolei.workspace import WorkspaceManager

    mgr = WorkspaceManager()
    mgr.ensure("k", session_id="s", label="l")
    written = [mgr.write_output("k", "v2_result.txt", "BY-ENGINE")]

    assert _required_file_present("v2_result.txt", written) is True, \
        "裸文件名落工作区应算交付（否则 3 节点互相覆盖的场景没法用工作区解）"


def test_contract_rejects_nested_relative_written_in_workspace(ws_root, tmp_path, monkeypatch):
    """含目录的相对路径: 契约严格按 cwd 判 → 落工作区会被判缺（**通电阻塞点**）。

    这条是**故意钉住现状**的负向对照，不是期望行为：
    编排接线点通电前必须先让 `_required_file_present` 认工作区 outputs/，
    否则「写进工作区」=「节点假失败」，用假失败换仓库干净不划算。
    通电时把这个用例改成 `is True`（并同步改注释），本文件就是那次改动的检查点。
    """
    from core.multi_agent_v2.agents.completion_contract import _required_file_present
    from core.xiaolei.workspace import WorkspaceManager

    cwd = tmp_path / "proj"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    mgr = WorkspaceManager()
    mgr.ensure("k2", session_id="s", label="l")
    written = [mgr.write_output("k2", "engine.js", "x")]
    # 工作区 outputs 下是 engine.js；任务要求的是 src/engine.js（含 `/` → 严格判）
    ws_nested = os.path.join(mgr.path_for("k2"), "outputs", "src", "engine.js")
    os.makedirs(os.path.dirname(ws_nested), exist_ok=True)
    open(ws_nested, "w", encoding="utf-8").write("x")

    assert _required_file_present("src/engine.js", [ws_nested]) is False, \
        "契约已认工作区 → 说明通电前置条件已补，本用例该翻成 is True 并更新注释"
